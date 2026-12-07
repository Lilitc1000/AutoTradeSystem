"""M3-e2 测试：指令解析 + 订阅执行链路 + dry-run（Fake 总线，不连 CTP）。"""

from __future__ import annotations

import asyncio
import json
import queue
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select

from futures_trading.common.security import hash_password
from futures_trading.common.types import Price, Quantity
from futures_trading.processes import trade_gateway as tg_module
from futures_trading.processes.trade_gateway import (
    INACTIVE_DRAIN_SECONDS,
    GatewaySession,
    TradeGateway,
    _AccountRouter,
    _consume_orders,
    _ensure_not_locked,
    _payload_to_command,
    _reject_order,
    _reserve_order,
    _ScopedBus,
)
from futures_trading.trading.application import account_service as account_service_module
from futures_trading.trading.application import broker_sync as broker_sync_module
from futures_trading.trading.application import fill_writer as fill_writer_module
from futures_trading.trading.application import lock_guard
from futures_trading.trading.application import margin_risk as margin_risk_module
from futures_trading.trading.application import order_projection as order_projection_module
from futures_trading.trading.application import outbox_consume_status as outbox_consume_status_module
from futures_trading.trading.application import protective_order_service as po_service
from futures_trading.trading.application import reconcile_status_store as reconcile_status_store_module
from futures_trading.trading.application import reconciliation_service as reconciliation_service_module
from futures_trading.trading.application import settlement as settlement_module
from futures_trading.trading.application.dtos import OrderCommand, Tick
from futures_trading.trading.application.fill_writer import FillWriter
from futures_trading.trading.application.lock_guard import LockedPositionError
from futures_trading.trading.application.order_projection import RESERVATION_REASON
from futures_trading.trading.application.reconciliation import compare_orders
from futures_trading.trading.domain.model.order import Direction, Offset, PriceType
from futures_trading.trading.infrastructure.ctp import adapters as adapters_module
from futures_trading.trading.infrastructure.market_data import (
    QuoteQuality,
    QuoteSnapshot,
    QuoteSnapshotReader,
    QuoteUnavailableReason,
)
from futures_trading.trading.infrastructure.messaging.bus_order_port import command_to_payload
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import manual_order as manual_module

PAYLOAD: dict[str, object] = {
    "instance_id": "i1",
    "contract": "rb2701",
    "symbol": "rb",
    "direction": "SHORT",
    "offset": "CLOSE_TODAY",
    "quantity": "3",
    "price_type": "LIMIT",
    "limit_price": "3067",
    "signal_id": "s-1",
}

_OUTBOX_ROWS: dict[str, Any] = {}


def _outbox_row(payload: dict[str, Any], outbox_id: str) -> SimpleNamespace:
    """O4-D：总线上只投递 outbox 信封；行内容与 payload 同源。"""
    return SimpleNamespace(
        outbox_id=outbox_id,
        status="PUBLISHED",
        result_code=None,
        account_id=payload.get("account_id"),
        expires_at=datetime.now(UTC) + timedelta(seconds=60),
        source=str(payload.get("source") or "MANUAL"),
        order_id=payload.get("order_id"),
        batch_id=payload.get("batch_id"),
        signal_id=payload.get("signal_id"),
        instance_id=payload.get("instance_id"),
        quantity=payload.get("quantity"),
        payload=payload,
    )


def _outbox_envelope(payload: dict[str, Any]) -> dict[str, Any]:
    """把 payload 包成 O4-D outbox 信封，并登记 fake 行（供 get_outbox）。"""
    outbox_id = str(payload.get("outbox_id") or f"ob-{uuid4().hex}")
    enriched = {**payload, "outbox_id": outbox_id}
    _OUTBOX_ROWS[outbox_id] = _outbox_row(enriched, outbox_id)
    return enriched


class FakeBus:
    """最小总线替身：可注入订阅消息 + 收集发布。

    O4-D 硬切后 ``trade.order`` 必须是 outbox 信封：本替身为缺少
    ``outbox_id`` 的旧 payload 自动补一个并登记 fake 行，供 ``get_outbox``
    返回；不改变任何执行/门控逻辑。
    """

    def __init__(self, messages: list[tuple[str, dict[str, Any]]] | None = None) -> None:
        self._messages = []
        for channel, payload in messages or []:
            if channel == "trade.order":
                outbox_id = str(payload.get("outbox_id") or f"ob-{uuid4().hex}")
                payload = {**payload, "outbox_id": outbox_id}
                _OUTBOX_ROWS[outbox_id] = _outbox_row(payload, outbox_id)
            self._messages.append((channel, payload))
        self.published: list[tuple[str, dict[str, Any]]] = []

    async def subscribe(self, *channels: str):  # noqa: ARG002 - 对齐真 bus 签名
        for channel, payload in self._messages:
            yield channel, payload
        # 让 gather 能正常退出（不再有新消息）
        await asyncio.sleep(0)

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        self.published.append((channel, payload))


@pytest.fixture(autouse=True)
def _stub_outbox_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """本文件不连 outbox 表：fake 行 + 状态写回 no-op（回执仍照常发布）。"""
    _OUTBOX_ROWS.clear()

    async def _get(outbox_id: str) -> Any:
        return _OUTBOX_ROWS.get(outbox_id)

    async def _noop(*_args: Any, **_kwargs: Any) -> bool:
        return True

    monkeypatch.setattr(tg_module, "get_outbox", _get)
    for name in ("mark_outbox_ack", "mark_outbox_reject", "mark_outbox_dead"):
        monkeypatch.setattr(tg_module, name, _noop)


async def _persist_simulated_protective_fill(
    db: Database, command: OrderCommand, quantity: Decimal | str, *, seq: int
) -> None:
    """模拟 FillWriter 把保护单成交落库（P0-B 的权威成交投影）。"""
    lots = Decimal(str(quantity))
    if lots <= 0 or not command.signal_id or not str(command.signal_id).startswith(
        "protective-"
    ):
        return
    suffix = uuid4().hex[:8]
    async with db.session() as session:
        order = models.Order(
            order_id=f"sim-{command.signal_id}-{seq}-{suffix}",
            idempotency_key=f"sim-{command.signal_id}-{seq}-{suffix}",
            account_id=command.account_id,
            instance_id=command.instance_id,
            signal_id=command.signal_id,
            contract=command.contract,
            symbol=command.symbol,
            direction=str(command.direction),
            offset=str(command.offset),
            quantity=lots,
            price_type=str(command.price_type),
            limit_price=Decimal("2990"),
            status="FILLED",
            filled_quantity=lots,
            avg_fill_price=Decimal("2990"),
        )
        session.add(order)
        await session.flush()
        session.add(
            models.Trade(
                order_pk=order.id,
                quantity=lots,
                price=Decimal("2990"),
                trade_id=f"SIM-{command.signal_id}-{seq}-{suffix}",
                trade_date=datetime.now(UTC).strftime("%Y%m%d"),
                ts=datetime.now(UTC),
            )
        )


class FakeExecutor:
    def __init__(
        self,
        *,
        completed: bool = True,
        raise_error: bool = False,
        db: Database | None = None,
    ) -> None:
        self._completed = completed
        self._raise = raise_error
        self._db = db
        self._seq = 0
        self.calls: list[OrderCommand] = []

    async def execute(
        self, command: OrderCommand, tick: Tick | None = None  # noqa: ARG002 - 协议签名
    ) -> Any:
        self.calls.append(command)
        if self._raise:
            raise RuntimeError("boom")
        from futures_trading.trading.application.execution import ExecutionResult

        result = ExecutionResult(
            requested=command.quantity,
            filled=command.quantity if self._completed else 1,
            remaining=(0 if self._completed else command.quantity - 1),
            attempts=1,
            avg_price=Decimal("3067"),
            completed=self._completed,
        )
        if self._db is not None and result.filled > 0:
            self._seq += 1
            await _persist_simulated_protective_fill(
                self._db, command, result.filled, seq=self._seq
            )
        return result


def test_payload_to_command_roundtrip() -> None:
    command = _payload_to_command(PAYLOAD)
    assert command.contract == "rb2701"
    assert command.symbol == "rb"
    assert command.direction is Direction.SHORT
    assert command.offset is Offset.CLOSE_TODAY
    assert command.quantity == 3
    assert command.price_type is PriceType.LIMIT
    assert command.limit_price == Decimal("3067")
    assert command.signal_id == "s-1"


def test_payload_defaults_and_symbol_fallback() -> None:
    command = _payload_to_command({"contract": "rb2701", "quantity": 1})
    assert command.symbol == "rb"  # 未给 symbol 时从合约推导
    assert command.direction is Direction.LONG
    assert command.offset is Offset.OPEN
    assert command.price_type is PriceType.LIMIT
    assert command.limit_price is None


def test_payload_idempotency_key_mismatch_is_rejected() -> None:
    """F-82：发送端与接收端计算的幂等键不一致 = 协议错误，fail-closed 丢弃。"""
    with pytest.raises(ValueError, match="idempotency_key"):
        _payload_to_command({**PAYLOAD, "idempotency_key": "forged-key"})


def test_payload_accepts_matching_idempotency_key() -> None:
    command = _payload_to_command(PAYLOAD)
    restored = _payload_to_command(
        {**PAYLOAD, "idempotency_key": command.idempotency_key}
    )
    assert restored.idempotency_key == command.idempotency_key


def test_command_payload_roundtrip_preserves_protective_fields() -> None:
    """P0-1：止损/止盈/移动止损字段必须经真实总线协议往返不丢失。"""
    command = OrderCommand(
        instance_id="manual",
        contract="rb2701",
        symbol="rb",
        direction=Direction.LONG,
        offset=Offset.OPEN,
        quantity=Quantity(Decimal("2")),
        price_type=PriceType.LIMIT,
        limit_price=Price(Decimal("3067")),
        signal_id="manual-p0-1",
        account_id=7,
        stop_loss_price=Price(Decimal("2950")),
        take_profit_price=Price(Decimal("3150")),
        trailing_mode="TICKS",
        trail_distance=Decimal("5"),
    )
    restored = _payload_to_command(command_to_payload(command))
    assert restored.stop_loss_price == Decimal("2950")
    assert restored.take_profit_price == Decimal("3150")
    assert restored.trailing_mode == "TICKS"
    assert restored.trail_distance == Decimal("5")


def _offline_gateway(bus: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """不连 CTP 的真实 CtpTradeGateway（submit/_on_trade 走真实适配器逻辑）。"""

    class _AliveWorker:
        exitcode = 0

        def is_alive(self) -> bool:
            return True

    monkeypatch.setattr(adapters_module, "_load_ctp", lambda: (None, None))
    gateway = adapters_module.CtpTradeGateway(adapters_module.CtpConfig(), bus)
    gateway._worker = _AliveWorker()  # noqa: SLF001
    gateway._cmd_queue = queue.Queue()  # noqa: SLF001
    gateway._ready.set()  # noqa: SLF001
    gateway._front_id = 1  # noqa: SLF001
    gateway._session_id = 2  # noqa: SLF001
    return gateway


async def _seed_manual_account(db: Database) -> tuple[int, models.WebUser]:
    async with db.session() as session:
        user = models.WebUser(
            username=f"p0-1-{datetime.now(UTC).timestamp()}",
            password_hash=hash_password("password8"),
            role="user",
        )
        session.add(user)
        await session.flush()
        account = models.TradeAccount(
            owner_id=user.id,
            name="p0-1",
            broker_id="9999",
            user_id=f"p0-1-{user.id}",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://a",
            trade_front="tcp://a",
            is_active=True,
        )
        session.add(account)
        await session.flush()
        return int(account.id), models.WebUser(
            id=user.id, username=user.username, password_hash="x", role="user"
        )


async def test_manual_protective_fields_survive_outbox_to_fill_writer(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-1 端到端：手动单 → outbox 协议 → CTP 适配器 → trade.fill → FillWriter → 保护单。"""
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
            await session.execute(
                select(models.OrderOutbox).where(
                    models.OrderOutbox.account_id == account_id
                )
            )
        ).scalar_one()
    assert outbox_row.status == "PENDING"
    assert outbox_row.outbox_id == result["outbox_ids"][0]
    command = _payload_to_command(outbox_row.payload)
    assert command.stop_loss_price == Decimal("2950")
    assert command.take_profit_price == Decimal("3150")
    assert command.trailing_mode == "TICKS"
    assert command.trail_distance == Decimal("5")

    fill_bus = FakeBus()
    gateway = _offline_gateway(_ScopedBus(fill_bus, account_id), monkeypatch)
    order = gateway.submit(command)
    assert gateway._protective[order.order_id]["stop_loss_price"] == Decimal("2950")  # noqa: SLF001

    order_ref = gateway._order_refs[order.order_id]  # noqa: SLF001
    await gateway._on_trade(  # noqa: SLF001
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
    monkeypatch.setattr(po_service, "database", db)
    assert await FillWriter().persist(fills[0]) is True

    async with db.session() as session:
        rows = (
            await session.execute(
                select(models.ProtectiveOrder).where(
                    models.ProtectiveOrder.account_id == account_id
                )
            )
        ).scalars().all()
    assert {row.kind for row in rows} == {"STOP_LOSS", "TAKE_PROFIT"}
    assert {row.trigger_price for row in rows} == {Decimal("2950"), Decimal("3150")}
    assert {row.status for row in rows} == {"ARMED"}
    assert {row.parent_order_id for row in rows} == {order.order_id}


async def test_consume_orders_publishes_status() -> None:
    executor = FakeExecutor()
    bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 1})])
    logger = __import__("logging").getLogger("test")
    await _consume_orders(executor, bus, logger)
    assert len(executor.calls) == 1
    assert executor.calls[0].contract == "rb2701"
    channel, payload = bus.published[0]
    assert channel == "trade.order.status"
    assert payload["status"] == "FILLED"
    assert payload["filled"] == "3"


async def test_partial_fill_status() -> None:
    executor = FakeExecutor(completed=False)
    bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 1})])
    await _consume_orders(executor, bus, __import__("logging").getLogger("test"))
    assert bus.published[0][1]["status"] == "PARTIAL"
    assert bus.published[0][1]["remaining"] == "2"


async def test_execution_error_publishes_error_status() -> None:
    executor = FakeExecutor(raise_error=True)
    bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 1})])
    await _consume_orders(executor, bus, __import__("logging").getLogger("test"))
    assert bus.published[0][1]["status"] == "ERROR"
    assert "boom" in str(bus.published[0][1]["msg"])


async def test_bad_payload_is_dropped() -> None:
    """非法方向：解析失败应丢弃并继续（不拖垮出口）。"""
    executor = FakeExecutor()
    bad = {**PAYLOAD, "direction": "SIDEWAYS"}
    bus = FakeBus([("trade.order", bad)])
    await _consume_orders(executor, bus, __import__("logging").getLogger("test"))
    assert executor.calls == []  # 未被下发
    assert bus.published == []


async def test_dry_run_does_not_execute() -> None:
    """dry-run：只解析并打印，不调用执行器（不占 CTP 连接）。"""
    bus = FakeBus([("trade.order", PAYLOAD)])
    await _consume_orders(None, bus, __import__("logging").getLogger("test"), dry_run=True)
    assert bus.published == []


async def test_idempotent_duplicate_order_is_suppressed_without_submit(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-82 A1-82-05：同 key 第二笔不下柜台 + 风险事件/审计。"""
    monkeypatch.setattr(order_projection_module, "database", db)
    await _seed_trade_account(db)
    executor = FakeExecutor()
    payload = {**PAYLOAD, "account_id": 1}
    bus = FakeBus([("trade.order", payload), ("trade.order", payload)])
    logger = __import__("logging").getLogger("test")

    await _consume_orders(executor, bus, logger, reserve=_reserve_order)

    assert len(executor.calls) == 1  # 第二笔被占位抑制，不重复下发
    # O4-D：首笔正常执行回执；第二笔占位孤儿/已下发不得再产生执行回执。
    filled = [
        item
        for channel, item in bus.published
        if channel == "trade.order.status" and item.get("status") == "FILLED"
    ]
    assert len(filled) == 1

    async with db.session() as session:
        order_count = (
            await session.execute(select(func.count()).select_from(models.Order))
        ).scalar_one()
        assert order_count == 1
        risk_count = (
            await session.execute(
                select(func.count())
                .select_from(models.RiskEvent)
                .where(models.RiskEvent.rule == order_projection_module.DUPLICATE_ORDER_RULE)
            )
        ).scalar_one()
        assert risk_count == 1
        audit_count = (
            await session.execute(
                select(func.count())
                .select_from(models.AuditLog)
                .where(
                    models.AuditLog.action
                    == order_projection_module.DUPLICATE_ORDER_AUDIT_ACTION
                )
            )
        ).scalar_one()
        assert audit_count == 1


async def test_idempotency_store_unavailable_rejects_order() -> None:
    """F-82：DB 不可用时拒绝报单（fail-closed），不得先下柜台再补记。"""
    executor = FakeExecutor()

    async def failing_reserve(command: OrderCommand) -> bool:  # noqa: ARG001 - 协议签名
        raise RuntimeError("db down")

    bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 1})])
    await _consume_orders(
        executor, bus, __import__("logging").getLogger("test"), reserve=failing_reserve
    )

    assert executor.calls == []
    # O4-D：占位存储不可用属基础设施暂态，保持 PUBLISHED 等 dispatcher 重发，
    # 不写终态、不发执行回执（由 outbox 状态与重试收敛）。
    assert bus.published == []


async def _seed_trade_account(
    db: Any, *, account_id: int = 1, owner_id: int = 1
) -> None:
    """seed 最小账号（orders.account_id 有 FK，占位行需要真实账号）。"""
    async with db.session() as session:
        session.add(
            models.WebUser(
                id=owner_id,
                username=f"gw-owner-{owner_id}",
                password_hash="x",
                role="user",
            )
        )
        await session.flush()
        session.add(
            models.TradeAccount(
                id=account_id,
                owner_id=owner_id,
                name=f"gw-acct-{account_id}",
                broker_id="9999",
                user_id=f"ctp-{account_id}",
                encrypted_password="x",
                md_front="tcp://md",
                trade_front="tcp://td",
            )
        )


async def _local_order_dicts(db: Any) -> list[dict[str, Any]]:
    async with db.session() as session:
        rows = (await session.execute(select(models.Order))).scalars().all()
    return [
        {
            "order_id": row.order_id,
            "contract": row.contract,
            "status": row.status,
            "quantity": str(row.quantity),
            "filled_quantity": str(row.filled_quantity),
            "order_ref": row.order_ref,
            "front_id": row.front_id,
            "session_id": row.session_id,
            "reject_reason": row.reject_reason,
        }
        for row in rows
    ]


async def test_idempotency_reservation_rejected_when_executor_raises(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-82 严重级：未下发柜台即失败 → 占位行 REJECTED，对账不再被阻断。"""
    monkeypatch.setattr(order_projection_module, "database", db)
    monkeypatch.setattr(outbox_consume_status_module, "database", db)  # O4-D：重复投递查订单状态
    await _seed_trade_account(db)
    executor = FakeExecutor(raise_error=True)
    payload = {**PAYLOAD, "account_id": 1}
    bus = FakeBus([("trade.order", payload), ("trade.order", payload)])

    await _consume_orders(
        executor,
        bus,
        __import__("logging").getLogger("test"),
        reserve=_reserve_order,
        reject=_reject_order,
    )

    # 第一笔执行异常、第二笔被同 key 占位抑制（仍未下发柜台）
    assert len(executor.calls) == 1
    async with db.session() as session:
        row = (await session.execute(select(models.Order))).scalars().one()
    assert row.status == "REJECTED"
    assert str(row.reject_reason).startswith(
        order_projection_module.RESERVATION_REJECTED_PREFIX
    )
    # 对账不得因占位行缺 OrderRef 而永久失败
    assert compare_orders(await _local_order_dicts(db), []) == ()
    # 第二笔重复投递由 outbox 抑制（订单已终态），不得再次执行。
    # 回执会同时写全局与账号频道；按 outbox_id 去重，只断言“一次重复抑制”。
    acked = {
        item.get("outbox_id")
        for _channel, item in bus.published
        if item.get("result_code") == "DUPLICATE_SUPPRESSED"
    }
    assert len(acked) == 1


async def test_idempotency_reservation_rejected_on_router_refusal(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-82 严重级：Router 前置拒绝（未连接/对账失败/账号停用）同样置终态。"""
    monkeypatch.setattr(order_projection_module, "database", db)
    await _seed_trade_account(db)

    async def no_prepare(_symbol: str, _account_id: int | None = None) -> None:
        return None

    router = _AccountRouter({}, no_prepare)
    bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 1})])

    await _consume_orders(
        router,
        bus,
        __import__("logging").getLogger("test"),
        reserve=_reserve_order,
        reject=_reject_order,
    )

    async with db.session() as session:
        row = (await session.execute(select(models.Order))).scalars().one()
    assert row.status == "REJECTED"
    assert str(row.reject_reason).startswith(
        order_projection_module.RESERVATION_REJECTED_PREFIX
    )
    assert compare_orders(await _local_order_dicts(db), []) == ()


class _SubmittedErrorExecutor(FakeExecutor):
    """模拟“已交给 OrderPort、执行期异常”：不得把占位行误置为废单。"""

    def has_submitted(self, _idempotency_key: str) -> bool:
        return True


async def test_submitted_order_exception_keeps_pending_and_reconcile_ok(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-82：已提交柜台的异常保留 PENDING；对账按占位标记跳过、不阻断账号。"""
    monkeypatch.setattr(order_projection_module, "database", db)
    await _seed_trade_account(db)
    executor = _SubmittedErrorExecutor(raise_error=True)
    bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 1})])

    await _consume_orders(
        executor,
        bus,
        __import__("logging").getLogger("test"),
        reserve=_reserve_order,
        reject=_reject_order,
    )

    async with db.session() as session:
        row = (await session.execute(select(models.Order))).scalars().one()
    assert row.status == "PENDING"
    assert row.reject_reason == RESERVATION_REASON
    assert compare_orders(await _local_order_dicts(db), []) == ()



class _RouterSession:
    def __init__(
        self, account_id: int, *, reconciled: bool = True, resync_complete: bool = True
    ) -> None:
        self.account_id = account_id
        self.reconciled = reconciled
        self.resync_complete = resync_complete
        self.active = True
        self.executed: list[OrderCommand] = []

        class _Exec:
            def __init__(self, owner: _RouterSession) -> None:
                self.owner = owner

            async def execute(self, command: OrderCommand) -> Any:
                self.owner.executed.append(command)
                from futures_trading.trading.application.execution import ExecutionResult

                return ExecutionResult(
                    requested=command.quantity,
                    filled=command.quantity,
                    remaining=Decimal("0"),
                    attempts=1,
                    avg_price=Decimal("1"),
                    completed=True,
                )

        self.executor = _Exec(self)


async def test_account_router_routes_by_account_id() -> None:
    sessions = {7: _RouterSession(7), 8: _RouterSession(8)}
    prepared: list[str] = []

    async def prepare(symbol: str, _account_id: int | None = None) -> None:
        prepared.append(symbol)

    router = _AccountRouter(sessions, prepare)
    command = _payload_to_command({**PAYLOAD, "account_id": 8})
    await router.execute(command)
    assert sessions[7].executed == []
    assert sessions[8].executed[0].account_id == 8
    assert prepared == ["rb"]


async def test_account_router_rejects_missing_or_unreconciled() -> None:
    sessions = {7: _RouterSession(7, reconciled=False)}
    router = _AccountRouter(sessions, lambda _s, _a=None: asyncio.sleep(0))
    with pytest.raises(RuntimeError, match="缺少 account_id"):
        await router.execute(_payload_to_command(PAYLOAD))
    # F-09=B：对账未通过只阻断新开仓（只减仓动作放行，见后续用例）。
    with pytest.raises(RuntimeError, match="对账未通过"):
        await router.execute(
            _payload_to_command({**PAYLOAD, "account_id": 7, "offset": "OPEN"})
        )


async def test_account_router_isolates_reconciled_state() -> None:
    """W2-09：A 对账失败只拒绝 A，B 仍可按自身状态报单。"""
    sessions = {7: _RouterSession(7, reconciled=False), 8: _RouterSession(8, reconciled=True)}
    router = _AccountRouter(sessions, lambda _s, _a=None: asyncio.sleep(0))
    open_payload = {**PAYLOAD, "offset": "OPEN"}
    with pytest.raises(RuntimeError, match="交易账号 7 对账未通过"):
        await router.execute(_payload_to_command({**open_payload, "account_id": 7}))
    await router.execute(_payload_to_command({**open_payload, "account_id": 8}))
    assert sessions[7].executed == []
    assert len(sessions[8].executed) == 1


async def test_account_router_allows_reduce_only_when_unreconciled() -> None:
    """F-09=B：reconciled=False 但 resync 完成时，平仓类只减仓指令放行。"""
    session = _RouterSession(7, reconciled=False)
    router = _AccountRouter({7: session}, lambda _s, _a=None: asyncio.sleep(0))
    with pytest.raises(RuntimeError, match="对账未通过"):
        await router.execute(
            _payload_to_command({**PAYLOAD, "account_id": 7, "offset": "OPEN"})
        )
    for offset in ("CLOSE", "CLOSE_TODAY", "CLOSE_YESTERDAY"):
        await router.execute(
            _payload_to_command({**PAYLOAD, "account_id": 7, "offset": offset})
        )
    assert [str(item.offset) for item in session.executed] == [
        "CLOSE",
        "CLOSE_TODAY",
        "CLOSE_YESTERDAY",
    ]


async def test_account_router_rejects_reduce_only_when_resync_incomplete() -> None:
    """F-09：只减仓不得绕过 resync 门控。"""
    session = _RouterSession(7, reconciled=False, resync_complete=False)
    router = _AccountRouter({7: session}, lambda _s, _a=None: asyncio.sleep(0))
    with pytest.raises(RuntimeError, match="重启同步未完成"):
        await router.execute(
            _payload_to_command({**PAYLOAD, "account_id": 7, "offset": "CLOSE"})
        )
    assert session.executed == []


async def test_account_router_rejects_draining_account() -> None:
    session = _RouterSession(7)
    session.active = False
    router = _AccountRouter({7: session}, lambda _s, _a=None: asyncio.sleep(0))
    with pytest.raises(RuntimeError, match="已停用"):
        await router.execute(_payload_to_command({**PAYLOAD, "account_id": 7}))


async def test_write_reconcile_status_uses_per_account_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """W2-09：状态写 trade:reconcile:<account_id>，不再用全局单键覆盖。"""
    written: dict[str, str] = {}
    reconcile_status_store_module.reset_reconcile_status_state()

    class _FakeRedis:
        async def set(self, key: str, value: str, ex: int | None = None) -> None:
            written[key] = value
            assert ex == 120

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(
        reconcile_status_store_module.redis_async, "from_url", lambda *_a, **_k: _FakeRedis()
    )

    class _Report:
        ok = False

        def to_dict(self) -> dict[str, Any]:
            return {
                "ok": False,
                "checked_at": "2026-11-04T10:00:00+08:00",
                "position_diffs": ["A"],
                "order_diffs": [],
                "trade_diffs": [],
            }

    await reconcile_status_store_module.write_reconcile_status(_Report(), account_id=7)  # noqa: SLF001
    await reconcile_status_store_module.write_reconcile_status(  # noqa: SLF001
        None, "柜台查询失败 ErrorID=9", account_id=8
    )
    assert reconcile_status_store_module.reconcile_key(7) in written
    assert reconcile_status_store_module.reconcile_block_key(7) in written
    assert written[reconcile_status_store_module.reconcile_block_key(7)] == "1"
    assert reconcile_status_store_module.reconcile_key(8) in written
    assert written[reconcile_status_store_module.reconcile_block_key(8)] == "1"
    assert reconcile_status_store_module.RECONCILE_KEY not in written  # 不再写全局单键
    assert "ErrorID=9" in written[reconcile_status_store_module.reconcile_key(8)]

    # 新字段：分类 + 重试元数据（旧字段仍保留）
    payload_7 = json.loads(written[reconcile_status_store_module.reconcile_key(7)])
    assert payload_7["status"] == "error"
    assert payload_7["error_class"] == "BROKER_DIFF"
    assert payload_7["last_sync_at"]
    assert payload_7["last_success_at"] is None
    assert payload_7["retry_count"] == 1
    # P2-13：周期对账失败 → 下一轮 60s，不是默认 2s。
    checked = datetime.fromisoformat(payload_7["checked_at"])
    next_retry = datetime.fromisoformat(payload_7["next_retry_at"])
    assert (next_retry - checked).total_seconds() == 60
    assert payload_7["block"] is True
    assert payload_7["external_orders"] is None
    assert payload_7["external_trades"] is None
    assert payload_7["backfill_stats"] is None
    payload_8 = json.loads(written[reconcile_status_store_module.reconcile_key(8)])
    assert payload_8["error_class"] == "QUERY_UNAVAILABLE"
    assert payload_8["retry_count"] == 1


async def test_write_reconcile_status_records_backfill_and_success_meta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """补账统计进 payload；成功后 retry_count 清零并写 last_success_at。"""
    written: dict[str, str] = {}
    reconcile_status_store_module.reset_reconcile_status_state()

    class _FakeRedis:
        async def set(self, key: str, value: str, ex: int | None = None) -> None:
            written[key] = value
            assert ex == 120

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(
        reconcile_status_store_module.redis_async, "from_url", lambda *_a, **_k: _FakeRedis()
    )

    class _FailedReport:
        def to_dict(self) -> dict[str, Any]:
            return {
                "ok": False,
                "checked_at": "2026-11-14T02:00:00+00:00",
                "position_diffs": [],
                "order_diffs": ["柜台活动委托本地不存在"],
                "trade_diffs": [],
            }

    class _OkReport:
        def to_dict(self) -> dict[str, Any]:
            return {
                "ok": True,
                "checked_at": "2026-11-14T02:01:00+00:00",
                "position_diffs": [],
                "order_diffs": [],
                "trade_diffs": [],
                "warnings": [],
            }

    await reconcile_status_store_module.write_reconcile_status(_FailedReport(), account_id=7)  # noqa: SLF001
    failed = json.loads(written[reconcile_status_store_module.reconcile_key(7)])
    assert failed["error_class"] == "BROKER_DIFF"
    assert failed["retry_count"] == 1
    failed_checked = datetime.fromisoformat(failed["checked_at"])
    failed_next = datetime.fromisoformat(failed["next_retry_at"])
    assert (failed_next - failed_checked).total_seconds() == 60
    assert failed["block"] is True

    stats = {
        "orders": 2,
        "external_orders": 1,
        "trades": 1,
        "external_trades": 1,
        "duplicates": 0,
        "skipped": 0,
    }
    await reconcile_status_store_module.write_reconcile_status(  # noqa: SLF001
        _OkReport(), account_id=7, backfill_stats=stats
    )
    recovered = json.loads(written[reconcile_status_store_module.reconcile_key(7)])
    assert recovered["ok"] is True
    assert recovered["status"] == "ready"
    assert recovered["error_class"] == "EXTERNAL_BACKFILL"
    assert recovered["retry_count"] == 0
    assert recovered["next_retry_at"] is None
    assert recovered["last_success_at"] == "2026-11-14T02:01:00+00:00"
    assert recovered["external_orders"] == 1
    assert recovered["external_trades"] == 1
    assert recovered["backfill_stats"] == stats


async def test_write_reconcile_status_redis_failure_keeps_pending_then_flushes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2-13：Redis 写失败记 pending dirty；恢复后下一轮立即补写，不留旧 ok=true。"""
    from redis.exceptions import ConnectionError as RedisConnectionError

    reconcile_status_store_module.reset_reconcile_status_state()
    written: dict[str, str] = {}
    calls = {"set": 0}

    class _FlakyRedis:
        async def set(self, key: str, value: str, ex: int | None = None) -> None:
            assert ex == 120
            calls["set"] += 1
            if calls["set"] == 1:
                raise RedisConnectionError("redis down")
            written[key] = value

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(
        reconcile_status_store_module.redis_async, "from_url", lambda *_a, **_k: _FlakyRedis()
    )
    # 第一次写失败：不抛异常，payload 进 pending。
    await reconcile_status_store_module.write_reconcile_status(  # noqa: SLF001
        None, "柜台查询失败", account_id=7
    )
    assert 7 in reconcile_status_store_module._RECONCILE_PENDING  # noqa: SLF001
    assert written == {}

    # Redis 恢复后由下一轮对账/预检开头 flush：立即补写，不等 60s。
    await reconcile_status_store_module.flush_pending_reconcile_status()  # noqa: SLF001
    assert 7 not in reconcile_status_store_module._RECONCILE_PENDING  # noqa: SLF001
    payload = json.loads(written[reconcile_status_store_module.reconcile_key(7)])
    assert payload["ok"] is False
    assert payload["block"] is True
    assert payload["error_class"] == "QUERY_UNAVAILABLE"
    assert written[reconcile_status_store_module.reconcile_block_key(7)] == "1"


async def test_rewrite_reconcile_schedule_clears_next_retry_for_immediate_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """resync 立即重跑（pending）时 next_retry_at 置空，retry_count 不重复增加。"""
    reconcile_status_store_module.reset_reconcile_status_state()
    written: dict[str, str] = {}

    class _FakeRedis:
        async def set(self, key: str, value: str, ex: int | None = None) -> None:
            assert ex == 120
            written[key] = value

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(
        reconcile_status_store_module.redis_async, "from_url", lambda *_a, **_k: _FakeRedis()
    )
    await reconcile_status_store_module.write_reconcile_status(  # noqa: SLF001
        None, "柜台查询失败", account_id=7
    )
    before = json.loads(written[reconcile_status_store_module.reconcile_key(7)])
    assert before["next_retry_at"] is not None
    assert before["retry_count"] == 1

    await reconcile_status_store_module.rewrite_reconcile_schedule(  # noqa: SLF001
        7, retry_delay_seconds=None
    )
    after = json.loads(written[reconcile_status_store_module.reconcile_key(7)])
    assert after["next_retry_at"] is None
    assert after["retry_count"] == 1
    assert after["error_class"] == "QUERY_UNAVAILABLE"
    assert after["block"] is True


async def test_write_preflight_status_pending_delete_flushes_after_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预检恢复需要删除全局 degraded；删除失败进 pending，恢复后补删。"""
    reconcile_status_store_module.reset_reconcile_status_state()
    data: dict[str, str] = {reconcile_status_store_module.RECONCILE_KEY: "{}"}
    calls = {"delete": 0}

    class _FlakyRedis:
        async def set(self, key: str, value: str, ex: int | None = None) -> None:
            assert ex == 120
            data[key] = value

        async def delete(self, *keys: str) -> None:
            calls["delete"] += 1
            if calls["delete"] == 1:
                from redis.exceptions import ConnectionError as RedisConnectionError

                raise RedisConnectionError("redis down")
            for key in keys:
                data.pop(key, None)

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(
        reconcile_status_store_module.redis_async, "from_url", lambda *_a, **_k: _FlakyRedis()
    )
    await reconcile_status_store_module.write_preflight_status(  # noqa: SLF001
        reconcile_status_store_module.StartupPreflight(ok=True, checked_at=datetime.now(UTC))
    )
    assert None in reconcile_status_store_module._RECONCILE_PENDING  # noqa: SLF001
    await reconcile_status_store_module.flush_pending_reconcile_status()  # noqa: SLF001
    assert None not in reconcile_status_store_module._RECONCILE_PENDING  # noqa: SLF001
    assert reconcile_status_store_module.RECONCILE_KEY not in data


def test_missing_schema_columns_lists_every_absence() -> None:
    existing = {
        "orders": {"id", "order_id"},
        "trades": set(),
        "trade_accounts": {"id", "owner_id"},
    }
    missing = tg_module._missing_schema_columns(existing)
    assert "orders.account_id" in missing
    assert "trades.order_pk" in missing
    assert "trade_accounts.user_id" in missing
    assert "trade_accounts.id" not in missing


async def test_startup_preflight_classifies_db_and_redis_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DB/Redis 异常分别归类；DB 不可用时不误报 schema 差异。"""
    from redis.exceptions import ConnectionError as RedisConnectionError
    from sqlalchemy.exc import OperationalError

    async def _db_down() -> None:
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    async def _schema_ok() -> None:
        return None

    async def _redis_down() -> None:
        raise RedisConnectionError("redis down")

    monkeypatch.setattr(tg_module, "_preflight_database", _db_down)
    monkeypatch.setattr(tg_module, "_preflight_schema", _schema_ok)
    monkeypatch.setattr(tg_module, "_preflight_redis", _redis_down)
    result = await tg_module._run_startup_preflight()
    assert result.ok is False
    classes = [cls for cls, _ in result.failures]
    assert classes == [
        tg_module.ReconcileFailureClass.LOCAL_DB,
        tg_module.ReconcileFailureClass.LOCAL_REDIS,
    ]


async def test_startup_preflight_marks_schema_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """缺列失败 → SCHEMA_MISMATCH（不是笼统 UNKNOWN/QUERY）。"""

    async def _ok() -> None:
        return None

    async def _schema_missing() -> None:
        raise tg_module.SchemaMismatchError("本地库关键列缺失：orders.account_id")

    monkeypatch.setattr(tg_module, "_preflight_database", _ok)
    monkeypatch.setattr(tg_module, "_preflight_schema", _schema_missing)
    monkeypatch.setattr(tg_module, "_preflight_redis", _ok)
    result = await tg_module._run_startup_preflight()
    assert result.ok is False
    assert result.failures[0][0] is tg_module.ReconcileFailureClass.SCHEMA_MISMATCH


async def test_schema_preflight_detects_missing_column_on_real_db(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实 PG：create_all 后预检通过；注入缺失列即 fail-closed。"""
    monkeypatch.setattr(tg_module, "database", db)
    await tg_module._preflight_schema()
    monkeypatch.setitem(
        tg_module.REQUIRED_SCHEMA_COLUMNS, "orders", ("id", "missing_column")
    )
    with pytest.raises(tg_module.SchemaMismatchError, match="orders.missing_column"):
        await tg_module._preflight_schema()


async def test_wait_for_preflight_retries_until_recovered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预检失败不退出：degraded 重试 10/20/30s，恢复后返回 True 才建 CTP 会话。"""
    gateway = TradeGateway([], dry_run=True)
    calls = {"count": 0}
    captured: list[tuple[reconcile_status_store_module.StartupPreflight, dict[str, Any]]] = []
    failures_left = 3

    async def _flaky() -> reconcile_status_store_module.StartupPreflight:
        calls["count"] += 1
        if calls["count"] <= failures_left:
            return reconcile_status_store_module.StartupPreflight(
                ok=False,
                checked_at=datetime.now(UTC),
                failures=(
                    (
                        tg_module.ReconcileFailureClass.LOCAL_REDIS,
                        "Redis ping 失败: redis down",
                    ),
                ),
            )
        return reconcile_status_store_module.StartupPreflight(ok=True, checked_at=datetime.now(UTC))

    async def _capture(
        result: reconcile_status_store_module.StartupPreflight,
        *,
        retry_delay_seconds: float | None = None,
    ) -> None:
        captured.append((result, {"retry_delay_seconds": retry_delay_seconds}))

    async def _fast_wait(awaitable: Any, timeout: float) -> Any:  # noqa: ARG001
        # 不让测试真的等 10/20/30s；delay 计算仍走真实路径。
        close = getattr(awaitable, "close", None)
        if callable(close):
            close()
        raise TimeoutError

    monkeypatch.setattr(tg_module, "_run_startup_preflight", _flaky)
    monkeypatch.setattr(reconcile_status_store_module, "write_preflight_status", _capture)
    monkeypatch.setattr(tg_module.asyncio, "wait_for", _fast_wait)
    try:
        recovered = await gateway._wait_for_preflight()  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    assert recovered is True
    assert calls["count"] == 4
    assert gateway._preflight_ok is True  # noqa: SLF001
    assert [status.ok for status, _kwargs in captured] == [False, False, False, True]
    # P2-13：失败重试间隔必须是 10/20/30s，与真实 sleep 一致。
    delays = [
        kwargs["retry_delay_seconds"]
        for status, kwargs in captured
        if not status.ok
    ]
    assert delays == [10, 20, 30]


async def test_write_preflight_status_writes_degraded_global_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预检失败写全局 degraded + block；恢复后删除全局键。"""
    data: dict[str, str] = {}
    reconcile_status_store_module.reset_reconcile_status_state()

    class _FakeRedis:
        async def set(self, key: str, value: str, ex: int | None = None) -> None:
            assert ex == 120
            data[key] = value
            assert ex == 120

        async def delete(self, *keys: str) -> None:
            for key in keys:
                data.pop(key, None)

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(
        reconcile_status_store_module.redis_async, "from_url", lambda *_a, **_k: _FakeRedis()
    )
    failed = reconcile_status_store_module.StartupPreflight(
        ok=False,
        checked_at=datetime.now(UTC),
        failures=(
            (
                tg_module.ReconcileFailureClass.SCHEMA_MISMATCH,
                "schema 检查失败：orders.account_id 缺失",
            ),
        ),
    )
    await reconcile_status_store_module.write_preflight_status(failed)  # noqa: SLF001
    payload = json.loads(data[reconcile_status_store_module.RECONCILE_KEY])
    assert payload["ok"] is False
    assert payload["status"] == "degraded"
    assert payload["error_class"] == "SCHEMA_MISMATCH"
    assert payload["retry_count"] == 1
    assert payload["block"] is True
    assert payload["last_success_at"] is None
    assert payload["failures"][0]["error_class"] == "SCHEMA_MISMATCH"
    checked = datetime.fromisoformat(payload["checked_at"])
    next_retry = datetime.fromisoformat(payload["next_retry_at"])
    # P2-13：默认预检退避 10s（真实 _wait_for_preflight 传 10/20/30）。
    assert (next_retry - checked).total_seconds() == 10
    assert data[reconcile_status_store_module.RECONCILE_BLOCK_KEY] == "1"

    await reconcile_status_store_module.write_preflight_status(  # noqa: SLF001
        reconcile_status_store_module.StartupPreflight(ok=True, checked_at=datetime.now(UTC))
    )
    assert reconcile_status_store_module.RECONCILE_KEY not in data
    assert reconcile_status_store_module.RECONCILE_BLOCK_KEY not in data


async def _seed_lock_position(db: Database, *, direction: str = "LONG") -> int:
    from datetime import UTC, datetime

    async with db.session() as session:
        account = models.TradeAccount(
            name="router-lock",
            broker_id="9999",
            user_id=f"router-lock-{datetime.now(UTC).timestamp()}",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://a",
            trade_front="tcp://a",
        )
        session.add(account)
        await session.flush()
        order = models.Order(
            order_id=f"router-lock-{account.id}",
            idempotency_key=f"router-lock-{account.id}",
            account_id=account.id,
            instance_id="i1",
            contract="rb2701",
            symbol="rb",
            direction=direction,
            offset="OPEN",
            quantity=Decimal("2"),
            price_type="LIMIT",
            limit_price=Decimal("3000"),
            status="SUBMITTED",
            filled_quantity=Decimal("0"),
            avg_fill_price=None,
            order_ref="555",
            front_id=9,
            session_id=10,
        )
        session.add(order)
        await session.flush()
        # 锁仓/对账只关心持仓方向；另造一笔成交使本地投影有 2 手多仓
        fill = models.Trade(
            order_pk=order.id, quantity=Decimal("2"), price=Decimal("3000"),
            ts=datetime.now(UTC),
        )
        session.add(fill)
        return int(account.id)


async def test_local_snapshot_returns_order_triplet_fields(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W1-04：_local_snapshot 必须带出 order_ref/front_id/session_id。"""
    monkeypatch.setattr(tg_module, "database", db)
    account_id = await _seed_lock_position(db)
    _positions, orders, _trades, skipped = await reconciliation_service_module.local_snapshot(account_id, database=db)
    assert skipped == 0
    assert orders[0]["order_ref"] == "555"
    assert orders[0]["front_id"] == 9
    assert orders[0]["session_id"] == 10


class _RestoreGateway:
    def __init__(self) -> None:
        self.restored: list[dict[str, Any]] = []

    def restore_orders(self, rows: list[dict[str, Any]]) -> None:
        self.restored.extend(rows)


async def test_refresh_session_orders_restores_from_db(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W1-03：重启后从 PG 恢复活动订单三件套（撤单不依赖纯内存）。"""
    monkeypatch.setattr(tg_module, "database", db)
    account_id = await _seed_lock_position(db)
    gateway = TradeGateway([], dry_run=True)
    try:
        session = GatewaySession(
            account_id=account_id,
            owner_id=None,
            user_id="u",
            gateway=_RestoreGateway(),
            executor=None,
        )
        await gateway._refresh_session_orders(session)  # noqa: SLF001
        restored = session.gateway.restored  # type: ignore[attr-defined]
        assert len(restored) == 1
        assert restored[0]["order_ref"] == "555"
        assert (restored[0]["front_id"], restored[0]["session_id"]) == (9, 10)
    finally:
        gateway._quote_redis.close()  # noqa: SLF001


async def test_strategy_router_rejects_locked_open_and_allows_close(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """策略入口（trade_gateway 路由）同样禁止反向开仓，平仓放行。"""
    monkeypatch.setattr(lock_guard, "database", db)

    async def no_broker(_account_id: int):
        return [], False

    monkeypatch.setattr(lock_guard, "broker_positions", no_broker)
    account_id = await _seed_lock_position(db)
    session = _RouterSession(account_id)
    router = _AccountRouter(
        {account_id: session},
        lambda _s, _a=None: asyncio.sleep(0),
        lock_check=_ensure_not_locked,
    )
    open_short = _payload_to_command(
        {**PAYLOAD, "account_id": account_id, "direction": "SHORT", "offset": "OPEN"}
    )
    with pytest.raises(LockedPositionError, match="锁仓"):
        await router.execute(open_short)
    assert session.executed == []

    close_short = _payload_to_command(
        {**PAYLOAD, "account_id": account_id, "direction": "SHORT", "offset": "CLOSE"}
    )
    await router.execute(close_short)
    assert session.executed[0].offset is Offset.CLOSE


class _CaptureBus:
    def __init__(self) -> None:
        self.published: list[tuple[str, dict[str, Any]]] = []

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        self.published.append((channel, payload))


async def test_scoped_bus_keeps_delayed_fill_account_id() -> None:
    """旧账号停用后到达的 trade.fill 必须保留原 account_id。"""
    parent = _CaptureBus()
    scoped = _ScopedBus(parent, 7)  # type: ignore[arg-type]
    await scoped.publish("trade.fill", {"order_id": "old-order"})
    await scoped.publish("trade.order.status", {"status": "FILLED"})
    assert parent.published[0][1]["account_id"] == 7
    assert "account_id" not in parent.published[2][1]


async def test_scoped_bus_dual_writes_account_scoped_fill() -> None:
    """F-11：trade.fill 全局频道保留给内部消费者，同时双写账号作用域频道。"""
    parent = _CaptureBus()
    scoped = _ScopedBus(parent, 7)  # type: ignore[arg-type]
    await scoped.publish("trade.fill", {"order_id": "o-1", "status": "FILLED"})
    assert [channel for channel, _ in parent.published] == [
        "trade.fill",
        "trade.fill.acct.7",
    ]
    assert parent.published[0][1] == {"order_id": "o-1", "status": "FILLED", "account_id": 7}
    assert parent.published[1][1] == parent.published[0][1]


async def test_publish_status_dual_writes_account_scoped_channel() -> None:
    """F-11：trade.order.status 双写账号作用域频道；缺 account_id 只发全局。"""
    bus = FakeBus()
    await tg_module._publish_status(
        bus, {"order_id": "o-1", "account_id": 7, "status": "FILLED"}
    )
    assert [channel for channel, _ in bus.published] == [
        "trade.order.status",
        "trade.order.status.acct.7",
    ]
    assert bus.published[0][1] == bus.published[1][1]

    bus_without_account = FakeBus()
    await tg_module._publish_status(
        bus_without_account, {"order_id": "o-2", "status": "ERROR"}
    )
    assert [channel for channel, _ in bus_without_account.published] == [
        "trade.order.status"
    ]


class _StopGateway:
    def __init__(self) -> None:
        self.stopped = False

    async def stop(self) -> None:
        self.stopped = True


async def test_deactivated_session_is_drained_before_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = TradeGateway([], dry_run=True)
    fake_gateway = _StopGateway()
    session = GatewaySession(
        account_id=7,
        owner_id=1,
        user_id="u",
        gateway=fake_gateway,
        executor=None,
        deactivated_at=asyncio.get_running_loop().time(),
    )
    session.active = False
    sessions = {7: session}

    async def no_configs() -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(gateway, "_active_configs", no_configs)
    try:
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())  # type: ignore[arg-type]
        assert 7 in sessions  # drain 窗口内保留旧会话
        assert fake_gateway.stopped is False
        session.deactivated_at = asyncio.get_running_loop().time() - INACTIVE_DRAIN_SECONDS - 1
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())  # type: ignore[arg-type]
        assert 7 not in sessions
        assert fake_gateway.stopped is True
    finally:
        gateway._quote_redis.close()


# ---- W1-08 重启同步 ----

_BEIJING = ZoneInfo("Asia/Shanghai")


async def _seed_resync_account(
    db: Database, *, user_id: str = "resync-user", trade_front: str = "tcp://a"
) -> int:
    async with db.session() as session:
        account = models.TradeAccount(
            name="resync-account",
            broker_id="9999",
            user_id=user_id,
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://a",
            trade_front=trade_front,
        )
        session.add(account)
        await session.flush()
        return int(account.id)


async def _wait_until(predicate: Any, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("等待条件超时")


def _account_snapshot(*, order_ref: str, trade_id: str) -> dict[str, Any]:
    """单账号柜台快照（订单/成交/持仓一致，时间落在当前交易日）。"""
    snapshot = _broker_snapshot()
    snapshot["orders"][0]["OrderRef"] = order_ref
    snapshot["trades"][0]["OrderRef"] = order_ref
    snapshot["trades"][0]["TradeID"] = trade_id
    return snapshot


async def _seed_trade_with_date(
    db: Database,
    account_id: int,
    *,
    trade_date: str,
    ts: datetime,
    quantity: str = "2",
    trade_id: str = "TR-OLD-DAY",
) -> int:
    """造一笔“柜台交易日 ≪ 本地自然日”的成交（复现 7x24 虚拟交易日）。"""
    async with db.session() as session:
        order = models.Order(
            order_id=f"old-{trade_id}",
            idempotency_key=f"old-{trade_id}",
            account_id=account_id,
            instance_id="manual",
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
                quantity=Decimal(quantity),
                price=Decimal("3000"),
                trade_id=trade_id,
                trade_date=trade_date,
                ts=ts,
            )
        )
        return int(order.id)


async def _seed_unidentified_trade(
    db: Database, account_id: int, *, ts: datetime
) -> int:
    """Wave 1-A 之前的旧成交：trade_date/trade_id 都为空。"""
    async with db.session() as session:
        order = models.Order(
            order_id=f"legacy-{ts.timestamp()}",
            idempotency_key=f"legacy-{ts.timestamp()}",
            account_id=account_id,
            instance_id="manual",
            contract="rb2701",
            symbol="rb",
            direction="LONG",
            offset="OPEN",
            quantity=Decimal("1"),
            price_type="LIMIT",
            limit_price=Decimal("3000"),
            status="FILLED",
            filled_quantity=Decimal("1"),
            avg_fill_price=Decimal("3000"),
        )
        session.add(order)
        await session.flush()
        session.add(
            models.Trade(
                order_pk=order.id,
                quantity=Decimal("1"),
                price=Decimal("3000"),
                ts=ts,
            )
        )
        return int(order.id)


def _old_trade_day() -> tuple[str, datetime]:
    """两天前的柜台交易日 + 北京时间 16:36（属于该交易日的日盘）。"""
    day = (datetime.now(_BEIJING) - timedelta(days=2)).date()
    return (
        day.strftime("%Y%m%d"),
        datetime(day.year, day.month, day.day, 16, 36, tzinfo=_BEIJING).astimezone(UTC),
    )


def _broker_snapshot() -> dict[str, Any]:
    """柜台快照：重启期间出现的外部订单 + 成交 + 持仓（订单/成交一致）。

    成交时间固定落在“当前交易日”内（21:00 界起点 + 1 小时），避免测试
    在 21:00 前后因今昨仓口径变化而假失败。
    """
    from futures_trading.trading.application.projections import trading_day_start

    moment = (
        trading_day_start(datetime.now(UTC)) + timedelta(hours=1)
    ).astimezone(_BEIJING)
    trade_date = moment.strftime("%Y%m%d")
    return {
        "positions": [
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": "2",
                "TodayPosition": "2",
                "YdPosition": "0",
            }
        ],
        "orders": [
            {
                "OrderRef": "101",
                "InstrumentID": "rb2701",
                "OrderStatus": "0",
                "OrderSubmitStatus": "0",
                "StatusMsg": "",
                "VolumeTotalOriginal": "2",
                "VolumeTraded": "2",
                "Direction": "0",
                "CombOffsetFlag": "0",
                "LimitPrice": "3067",
                "FrontID": "1",
                "SessionID": "2",
            }
        ],
        "trades": [
            {
                "OrderRef": "101",
                "InstrumentID": "rb2701",
                "TradeID": "TR-1",
                "Volume": "2",
                "Price": "3067",
                "Direction": "0",
                "OffsetFlag": "0",
                "TradeDate": trade_date,
                "TradeTime": moment.strftime("%H:%M:%S"),
            }
        ],
    }


class _ResyncGateway:
    """重启同步用 gateway 替身（只提供查询/代理接口）。"""

    def __init__(self, snapshot: dict[str, Any] | Exception, *, epoch: int = 2) -> None:
        self._snapshot = snapshot
        self.session_epoch = epoch
        self.ready = True

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def reconciliation_snapshot(self) -> dict[str, Any]:
        if isinstance(self._snapshot, Exception):
            raise self._snapshot
        return self._snapshot

    def account_snapshot(self) -> dict[str, Any]:
        return {"Available": "100000"}

    def restore_orders(self, rows: list[dict[str, Any]]) -> None:
        self.restored = rows

    def position_snapshot(self) -> list[dict[str, Any]]:
        if isinstance(self._snapshot, Exception):
            raise self._snapshot
        return list(self._snapshot.get("positions") or [])


async def _silence_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    async def noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(reconcile_status_store_module, "write_reconcile_status", noop)
    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", noop)
    monkeypatch.setattr(reconcile_status_store_module, "rewrite_reconcile_schedule", noop)


async def test_restart_resync_applies_snapshot_then_reconciles(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W1-08：先 fail-closed → 应用 ORDER/TRADE 快照 → 对账通过后恢复 true。"""
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_resync_account(db)
    gateway = TradeGateway([], dry_run=True)
    fake = _ResyncGateway(_broker_snapshot())
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=fake,
        executor=None,
        reconciled=True,  # 旧会话的结论：重启后不得沿用
        epoch=1,
    )
    try:
        await gateway._resync_session(session)  # noqa: SLF001
    finally:
        gateway._quote_redis.close()

    assert session.reconciled is True
    assert session.resync_complete is True
    assert session.epoch == 2
    async with db.session() as db_session:
        orders = (await db_session.execute(select(models.Order))).scalars().all()
        trades = (await db_session.execute(select(models.Trade))).scalars().all()
    assert len(orders) == 1
    order = orders[0]
    assert order.order_id == "ctp:1:2:101"  # 外部终端订单也能在本地出现
    assert order.account_id == account_id
    assert order.quantity == Decimal("2")
    assert order.filled_quantity == Decimal("2")
    assert order.status == "FILLED"
    assert len(trades) == 1
    assert trades[0].trade_id == "TR-1"
    assert trades[0].quantity == Decimal("2")

    # 再同步一次：trade_id 幂等，不新增行、状态不回退
    await gateway._resync_session(session)  # noqa: SLF001
    async with db.session() as db_session:
        trade_count = (
            await db_session.execute(select(func.count()).select_from(models.Trade))
        ).scalar_one()
        order = (await db_session.execute(select(models.Order))).scalars().one()
    assert trade_count == 1
    assert order.filled_quantity == Decimal("2")
    assert order.status == "FILLED"

    # 更旧的柜台快照（SUBMITTED/成交量 1）不能让本地状态/累计量回退
    stale = _broker_snapshot()
    stale["orders"][0].update({"OrderStatus": "2", "VolumeTraded": "1"})
    await broker_sync_module.apply_broker_snapshot(stale, account_id=account_id)
    async with db.session() as db_session:
        order = (await db_session.execute(select(models.Order))).scalars().one()
    assert order.status == "FILLED"
    assert order.filled_quantity == Decimal("2")

    # 停机期间柜台撤单也能补齐（挂单 → 撤单）
    placeholder = {
        "positions": [],
        "orders": [
            {
                "OrderRef": "102",
                "InstrumentID": "rb2701",
                "OrderStatus": "2",
                "OrderSubmitStatus": "0",
                "StatusMsg": "",
                "VolumeTotalOriginal": "1",
                "VolumeTraded": "0",
                "Direction": "0",
                "CombOffsetFlag": "0",
                "LimitPrice": "3100",
                "FrontID": "1",
                "SessionID": "2",
            }
        ],
        "trades": [],
    }
    await broker_sync_module.apply_broker_snapshot(placeholder, account_id=account_id)
    placeholder["orders"][0].update({"OrderStatus": "4", "OrderSubmitStatus": "1"})
    await broker_sync_module.apply_broker_snapshot(placeholder, account_id=account_id)
    async with db.session() as db_session:
        cancelled = (
            await db_session.execute(
                select(models.Order).where(models.Order.order_id == "ctp:1:2:102")
            )
        ).scalars().one()
    assert cancelled.status == "CANCELLED"
    assert cancelled.filled_quantity == Decimal("0")


async def test_restart_resync_passes_backfill_stats_to_reconcile_status(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """外部补账统计（订单/成交）必须进入对账 payload，供 EXTERNAL_BACKFILL 分类。"""
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(broker_sync_module, "database", db)

    async def _noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    captured: list[dict[str, Any]] = []

    async def _capture(
        report: object,  # noqa: ARG001 - 只采集 backfill_stats
        error: str | None = None,  # noqa: ARG001
        *,
        account_id: int | None = None,  # noqa: ARG001
        **kwargs: Any,
    ) -> None:
        captured.append(kwargs)

    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", _noop)
    monkeypatch.setattr(reconcile_status_store_module, "write_reconcile_status", _capture)
    account_id = await _seed_resync_account(db)
    gateway = TradeGateway([], dry_run=True)
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=_ResyncGateway(_broker_snapshot()),
        executor=None,
        reconciled=False,
        epoch=1,
    )
    try:
        await gateway._resync_session(session)  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    assert captured
    stats = captured[-1]["backfill_stats"]
    assert stats["external_orders"] == 1
    assert stats["external_trades"] == 1
    assert stats["trades"] == 1


@pytest.mark.parametrize(
    ("retry_count", "expected"),
    [(1, 2.0), (2, 4.0), (3, 8.0), (4, 16.0), (5, 30.0), (9, 30.0)],
)
def test_resync_retry_delay_matches_actual_schedule(
    retry_count: int, expected: float
) -> None:
    """P2-13：resync 退避 2/4/8/16/30s 与实际调度同源。"""
    assert tg_module._resync_retry_delay(retry_count) == expected


async def test_restart_resync_failure_next_retry_matches_backoff(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """resync 失败写入的 next_retry_at 必须按真实退避（此例第 4 次 → 16s）。"""
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    reconcile_status_store_module.reset_reconcile_status_state()

    async def _noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    captured: list[dict[str, Any]] = []

    async def _capture(
        report: object,  # noqa: ARG001 - 只采集退避/分类 kwargs
        error: str | None = None,  # noqa: ARG001
        *,
        account_id: int | None = None,  # noqa: ARG001
        **kwargs: Any,
    ) -> None:
        captured.append(kwargs)

    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", _noop)
    monkeypatch.setattr(reconcile_status_store_module, "write_reconcile_status", _capture)
    account_id = await _seed_resync_account(db)
    gateway = TradeGateway([], dry_run=True)
    gateway._resync_retries[account_id] = 3  # noqa: SLF001 - 已有 3 次失败
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=_ResyncGateway(TimeoutError("柜台查询超时")),
        executor=None,
        reconciled=False,
        epoch=1,
    )
    try:
        assert await gateway._resync_session(session) is False  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    assert captured[-1]["retry_delay_seconds"] == 16
    assert (
        captured[-1]["error_class"]
        is tg_module.ReconcileFailureClass.QUERY_UNAVAILABLE
    )


async def test_restart_resync_query_timeout_keeps_fail_closed(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """查询超时不能当“柜台无数据”：保持 reconciled=False，不写脏数据。"""
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_resync_account(db)
    gateway = TradeGateway([], dry_run=True)
    fake = _ResyncGateway(TimeoutError("柜台查询超时"))
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=fake,
        executor=None,
        reconciled=True,
        epoch=1,
    )
    try:
        await gateway._resync_session(session)  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    assert session.reconciled is False
    assert session.resync_complete is False
    async with db.session() as db_session:
        count = (
            await db_session.execute(select(func.count()).select_from(models.Order))
        ).scalar_one()
    assert count == 0


async def test_reconcile_query_error_fail_closed_then_recovers(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W2-08：查询 ErrorID!=0 时保持阻断；下一次成功才恢复 reconciled。"""
    monkeypatch.setattr(tg_module, "database", db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_resync_account(db)
    captured: list[tuple[object, str | None, int | None, dict[str, Any]]] = []

    async def _capture(
        report: object,
        error: str | None = None,
        *,
        account_id: int | None = None,
        **kwargs: Any,
    ) -> None:
        captured.append((report, error, account_id, kwargs))

    monkeypatch.setattr(reconcile_status_store_module, "write_reconcile_status", _capture)

    class _FlakyGateway:
        session_epoch = 5

        def __init__(self) -> None:
            self.calls = 0

        async def reconciliation_snapshot(self) -> dict[str, Any]:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("柜台查询失败 query_order ErrorID=7 查询权限不足")
            return {"positions": [], "orders": [], "trades": []}

        def account_snapshot(self) -> dict[str, Any]:
            return {"Balance": "100000", "Available": "90000"}

    fake = _FlakyGateway()
    gateway = TradeGateway([], dry_run=True)
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=fake,
        executor=None,
        reconciled=False,
        epoch=5,
        resync_complete=True,
    )
    try:
        await gateway._reconcile_session(session)  # noqa: SLF001
        assert session.reconciled is False
        assert captured[-1][2] == account_id
        assert "ErrorID=7" in str(captured[-1][1])
        assert captured[-1][0] is None
        assert (
            captured[-1][3]["error_class"]
            is tg_module.ReconcileFailureClass.QUERY_UNAVAILABLE
        )
        await gateway._reconcile_session(session)  # noqa: SLF001
        assert session.reconciled is True
        assert captured[-1][0] is not None
        assert captured[-1][0].ok is True  # type: ignore[attr-defined]
    finally:
        gateway._quote_redis.close()
    async with db.session() as db_session:
        assert (
            await db_session.execute(select(func.count()).select_from(models.Order))
        ).scalar_one() == 0
        assert (
            await db_session.execute(select(func.count()).select_from(models.Trade))
        ).scalar_one() == 0


async def test_settlement_session_equity_uses_balance(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W2-05：日终结算快照 equity 取 Balance，不取 Available；按账号落库。"""
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(settlement_module, "database", db)
    monkeypatch.setattr(tg_module, "should_snapshot", lambda _now: True)
    account_id = await _seed_resync_account(db)

    class _SettlementGateway:
        session_epoch = 1

        async def reconciliation_snapshot(self) -> dict[str, Any]:
            return {"positions": [], "orders": [], "trades": []}

        def balance_snapshot(self) -> Decimal:
            return Decimal("123456.78")

        def account_snapshot(self) -> dict[str, Any]:
            return {"Balance": "123456.78", "Available": "80000.00"}

    gateway = TradeGateway([], dry_run=True)
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=_SettlementGateway(),
        executor=None,
        reconciled=True,
    )
    try:
        await gateway._settlement_session(session)  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.Settlement))).scalars().one()
    assert row.account_id == account_id
    assert row.source == f"ctp:{account_id}"
    assert row.diff_summary["equity"] == "123456.78"


async def test_router_rejects_old_reconciled_after_session_restart() -> None:
    """worker 重启后（epoch 变化）旧 reconciled=true 不得放行新单。"""
    session = _RouterSession(7)
    session.gateway = type("_EpochGateway", (), {"session_epoch": 2})()
    session.epoch = 1
    router = _AccountRouter({7: session}, lambda _s, _a=None: asyncio.sleep(0))
    with pytest.raises(RuntimeError, match="会话已重建"):
        await router.execute(_payload_to_command({**PAYLOAD, "account_id": 7}))
    assert session.executed == []
    assert session.reconciled is False  # 旧结论被撤销
    assert session.resync_complete is False  # 保护单不得再用旧投影


# ---- W1-09 保护单与对账解耦 ----


class _ProtectiveGateway:
    ready = True

    def __init__(
        self, *, total: str | int = "3", today: str | int | None = None, yesterday: str | int = "0"
    ) -> None:
        self._total = str(total)
        self._today = str(total if today is None else today)
        self._yesterday = str(yesterday)

    def position_snapshot(self) -> list[dict[str, Any]]:
        return [
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": self._total,
                "TodayPosition": self._today,
                "YdPosition": self._yesterday,
            }
        ]


async def _seed_protective(
    db: Database,
    *,
    quantity: str = "2",
    instance_id: str | None = None,
    parent_order_id: str | None = None,
    status: str = "ARMED",
    protective_id: str = "po-w1-09",
) -> tuple[int, int]:
    async with db.session() as session:
        user = models.WebUser(
            username=f"w1-09-{datetime.now(UTC).timestamp()}",
            password_hash=hash_password("password8"),
            role="user",
        )
        session.add(user)
        await session.flush()
        account = models.TradeAccount(
            owner_id=user.id,
            name="w1-09",
            broker_id="9999",
            user_id="w1-09",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://a",
            trade_front="tcp://a",
        )
        session.add(account)
        await session.flush()
        session.add(
            models.ProtectiveOrder(
                protective_id=protective_id,
                owner_id=user.id,
                account_id=account.id,
                instance_id=instance_id,
                parent_order_id=parent_order_id,
                contract="rb2701",
                symbol="rb",
                position_direction="LONG",
                kind="STOP_LOSS",
                trigger_price=Decimal("3000"),
                trigger_when="LTE",
                quantity=Decimal(quantity),
                status=status,
            )
        )
        return int(user.id), int(account.id)


async def _seed_parent_fill(
    db: Database,
    *,
    account_id: int,
    order_id: str,
    quantity: str = "6",
    filled: str = "6",
    contract: str = "rb2701",
) -> None:
    """父开仓单 + 成交投影（用于保护单本单剩余量口径）。"""
    async with db.session() as session:
        order = models.Order(
            order_id=order_id,
            idempotency_key=order_id,
            account_id=account_id,
            instance_id="manual",
            contract=contract,
            symbol="".join(ch for ch in contract if not ch.isdigit()),
            direction="LONG",
            offset="OPEN",
            quantity=Decimal(quantity),
            price_type="LIMIT",
            limit_price=Decimal("3000"),
            status="FILLED" if Decimal(filled) >= Decimal(quantity) else "PARTIAL",
            filled_quantity=Decimal(filled),
            avg_fill_price=Decimal("3000"),
        )
        session.add(order)
        await session.flush()
        if Decimal(filled) > 0:
            session.add(
                models.Trade(
                    order_pk=order.id,
                    quantity=Decimal(filled),
                    price=Decimal("3000"),
                    trade_id=f"TR-{order_id}",
                    trade_date=datetime.now(UTC).strftime("%Y%m%d"),
                    ts=datetime.now(UTC),
                )
            )


async def _seed_protective_close(
    db: Database,
    *,
    account_id: int,
    protective_id: str,
    quantity: str,
    order_ref: str | None = None,
    status: str = "FILLED",
) -> None:
    """本保护单历史平仓成交（signal_id=protective-{id}）。"""
    suffix = uuid4().hex[:8]
    async with db.session() as session:
        order = models.Order(
            order_id=f"close-{protective_id}-{suffix}",
            idempotency_key=f"close-{protective_id}-{suffix}",
            account_id=account_id,
            instance_id="protective",
            signal_id=f"protective-{protective_id}",
            contract="rb2701",
            symbol="rb",
            direction="SHORT",
            offset="CLOSE_TODAY",
            quantity=Decimal(quantity),
            price_type="LIMIT",
            limit_price=Decimal("2990"),
            status=status,
            filled_quantity=Decimal(quantity) if status == "FILLED" else Decimal("0"),
            order_ref=order_ref,
        )
        session.add(order)
        await session.flush()
        if status == "FILLED":
            session.add(
                models.Trade(
                    order_pk=order.id,
                    quantity=Decimal(quantity),
                    price=Decimal("2990"),
                    trade_id=f"TR-CLOSE-{protective_id}-{suffix}",
                    trade_date=datetime.now(UTC).strftime("%Y%m%d"),
                    ts=datetime.now(UTC),
                )
            )


async def _seed_residual_order(
    db: Database,
    *,
    account_id: int,
    protective_id: str,
    order_ref: str = "9001",
    status: str = "SUBMITTED",
) -> str:
    order_id = f"residual-{protective_id}-{uuid4().hex[:8]}"
    async with db.session() as session:
        session.add(
            models.Order(
                order_id=order_id,
                idempotency_key=order_id,
                account_id=account_id,
                instance_id="protective",
                signal_id=f"protective-{protective_id}",
                contract="rb2701",
                symbol="rb",
                direction="SHORT",
                offset="CLOSE_TODAY",
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal("2990"),
                status=status,
                filled_quantity=Decimal("0"),
                order_ref=order_ref,
            )
        )
    return order_id


async def test_protective_triggers_when_reconciled_false_and_is_idempotent(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W1-09：对账失败时保护单仍触发；重复 tick 不重复平仓；普通开仓仍被拒。"""
    monkeypatch.setattr(po_service, "database", db)
    owner_id, account_id = await _seed_protective(db)
    executor = FakeExecutor(db=db)
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway(),
        executor=executor,
        reconciled=False,  # 对账失败
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    monkeypatch.setattr(
        gateway,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=datetime.now(UTC),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
        await gateway._check_protectives({account_id: session})  # noqa: SLF001  # 重复 tick
    finally:
        gateway._quote_redis.close()

    assert len(executor.calls) == 1
    command = executor.calls[0]
    assert command.account_id == account_id
    assert command.quantity == Decimal("2")  # 保护单剩余量
    assert command.direction is Direction.SHORT
    assert command.offset is Offset.CLOSE_TODAY
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
    assert row.status == "FILLED"
    assert row.executed_order_id == "protective-po-w1-09"

    # 解耦只针对保护单：同一 session 的普通开仓仍被对账门控拒绝
    router = _AccountRouter({account_id: session}, lambda _s, _a=None: asyncio.sleep(0))
    with pytest.raises(RuntimeError, match="对账未通过"):
        await router.execute(
            _payload_to_command(
                {**PAYLOAD, "account_id": account_id, "direction": "LONG", "offset": "OPEN"}
            )
        )
    assert len(executor.calls) == 1


async def _seed_instance_fill(
    db: Database,
    *,
    instance_id: str,
    quantity: str = "2",
    contract: str = "rb2701",
    account_id: int | None = None,
) -> None:
    async with db.session() as session:
        order = models.Order(
            order_id=f"seed-{instance_id}",
            idempotency_key=f"seed-{instance_id}",
            account_id=account_id,
            instance_id=instance_id,
            contract=contract,
            symbol="".join(ch for ch in contract if not ch.isdigit()),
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
                quantity=Decimal(quantity),
                price=Decimal("3000"),
                ts=datetime.now(UTC),
            )
        )


async def _seed_instance_close_fill(
    db: Database,
    *,
    instance_id: str,
    quantity: str = "1",
    contract: str = "rb2701",
    account_id: int | None = None,
) -> None:
    """种一笔策略平仓成交（卖出平多），用于实例持仓投影减量。"""
    async with db.session() as session:
        order = models.Order(
            order_id=f"seed-close-{instance_id}",
            idempotency_key=f"seed-close-{instance_id}",
            account_id=account_id,
            instance_id=instance_id,
            contract=contract,
            symbol="".join(ch for ch in contract if not ch.isdigit()),
            direction="SHORT",
            offset="CLOSE_TODAY",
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
                quantity=Decimal(quantity),
                price=Decimal("3000"),
                ts=datetime.now(UTC),
            )
        )


class _FailingProtectiveGateway:
    ready = True

    def position_snapshot(self) -> list[dict[str, Any]]:
        raise TimeoutError("柜台持仓查询超时")


async def test_protective_instance_waits_for_resync_then_triggers_when_reconciled_false(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-5：重连同步未完成不得误标 REJECTED；同步完成且对账失败仍须触发。"""
    monkeypatch.setattr(po_service, "database", db)
    monkeypatch.setattr(tg_module, "database", db)
    owner_id, account_id = await _seed_protective(
        db, instance_id="inst-resync", quantity="2"
    )
    executor = FakeExecutor(db=db)
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway(),
        executor=executor,
        reconciled=False,
        resync_complete=False,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    monkeypatch.setattr(
        gateway,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=datetime.now(UTC),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
        async with db.session() as db_session:
            row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
        assert executor.calls == []
        assert row.status == "ARMED"  # 同步未完成：延后，不得 REJECTED

        # 重连同步完成（本地 trades 已补拉）且对账仍失败 → 保护单必须触发
        await _seed_instance_fill(db, instance_id="inst-resync", quantity="2")
        session.resync_complete = True
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
        await gateway._check_protectives({account_id: session})  # noqa: SLF001  # 重复 tick
    finally:
        gateway._quote_redis.close()

    assert len(executor.calls) == 1
    assert executor.calls[0].quantity == Decimal("2")
    assert executor.calls[0].direction is Direction.SHORT
    assert executor.calls[0].offset is Offset.CLOSE_TODAY
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
    assert row.status == "FILLED"
    assert row.executed_order_id == "protective-po-w1-09"


async def test_protective_position_query_failure_delays_instead_of_rejecting(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-5：柜台持仓查询失败时延后，不得把 ARMED 标成无持仓 REJECTED。"""
    monkeypatch.setattr(po_service, "database", db)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    executor = FakeExecutor()
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_FailingProtectiveGateway(),
        executor=executor,
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    monkeypatch.setattr(
        gateway,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=datetime.now(UTC),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    assert executor.calls == []
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
    assert row.status == "ARMED"
    assert row.error is None


async def test_sync_sessions_runs_full_resync_on_first_connect(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W1-08：网关进程重启后首次连接也要补拉快照（不只是周期对账）。"""
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_resync_account(db)
    fake_gateway = _ResyncGateway(_broker_snapshot(), epoch=1)

    import futures_trading.trading.infrastructure.ctp.adapters as adapters_module

    monkeypatch.setattr(
        adapters_module, "CtpTradeGateway", lambda *_a, **_kw: fake_gateway
    )
    gateway = TradeGateway([], dry_run=True)

    async def active_configs() -> list[dict[str, Any]]:
        return [
            {
                "account_id": account_id,
                "owner_id": None,
                "user_id": "resync-user",
                "broker_id": "9999",
                "password": "x",
                "app_id": "",
                "auth_code": "",
                "md_front": "tcp://a",
                "trade_front": "tcp://a",
            }
        ]

    sessions: dict[int, GatewaySession] = {}
    monkeypatch.setattr(gateway, "_active_configs", active_configs)
    # 本用例验证重启补拉，不验证窗口门控；固定为允许，避免依赖真实时钟。
    monkeypatch.setattr(tg_module, "trade_connection_allowed", lambda *_a, **_k: True)
    try:
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    assert account_id in sessions
    assert sessions[account_id].reconciled is True
    assert sessions[account_id].epoch == 1
    async with db.session() as db_session:
        orders = (await db_session.execute(select(models.Order))).scalars().all()
        trades = (await db_session.execute(select(models.Trade))).scalars().all()
    assert [order.order_id for order in orders] == ["ctp:1:2:101"]
    assert [trade.trade_id for trade in trades] == ["TR-1"]


# ---- F80-D：CTP 服务窗口（trade_gateway）----


class _WindowGateway:
    """窗口门控测试用的交易会话替身（记录 start/stop）。"""

    session_epoch = 0

    def __init__(self) -> None:
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True


def _window_config(profile: str = "SIMNOW_7X24") -> dict[str, Any]:
    return {
        "account_id": 318,
        "owner_id": None,
        "environment": "SIM",
        "ctp_session_profile": profile,
        "user_id": "window-user",
        "broker_id": "9999",
        "password": "x",
        "app_id": "",
        "auth_code": "",
        "md_front": "tcp://a",
        "trade_front": "tcp://a",
    }


def _patch_window_gateway(
    monkeypatch: pytest.MonkeyPatch,
    gateway: TradeGateway,
) -> list[_WindowGateway]:
    """替换 CTP 网关工厂并跳过首连 resync（窗口测试不建真实 PG 行）。"""
    created: list[_WindowGateway] = []

    def factory(*_args: Any, **_kwargs: Any) -> _WindowGateway:
        item = _WindowGateway()
        created.append(item)
        return item

    async def skip_resync(_session: Any) -> bool:
        return True

    monkeypatch.setattr(adapters_module, "CtpTradeGateway", factory)
    monkeypatch.setattr(gateway, "_resync_session", skip_resync)
    return created


async def test_sync_sessions_does_not_start_simnow_7x24_outside_service_window(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """F80-D：SIMNOW_7X24 窗口外不启动交易 worker，只打一条含下次窗口的 INFO。"""
    gateway = TradeGateway([], dry_run=True)
    async def active_configs() -> list[dict[str, Any]]:
        return [_window_config()]

    monkeypatch.setattr(gateway, "_active_configs", active_configs)
    monkeypatch.setattr(
        tg_module, "trade_connection_allowed", lambda *_a, **_k: False
    )
    created = _patch_window_gateway(monkeypatch, gateway)
    sessions: dict[int, GatewaySession] = {}
    try:
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())  # noqa: SLF001
        # 5s 周期重复调用不得刷屏：同一关闭期只记录一次。
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())  # noqa: SLF001
    finally:
        gateway._quote_redis.close()

    assert sessions == {}
    assert created == []
    output = capfd.readouterr().out
    assert output.count("不在交易连接窗口") == 1
    assert "SIMNOW_7X24" in output
    assert "下次窗口开启" in output


async def test_sync_sessions_stops_existing_session_outside_service_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """窗口外已有会话：主动停止交易 worker（不重连），避免持续 4097。"""
    gateway = TradeGateway([], dry_run=True)
    fake_gateway = _WindowGateway()
    session = GatewaySession(
        account_id=318,
        owner_id=None,
        user_id="window-user",
        gateway=fake_gateway,
        executor=None,
    )
    sessions = {318: session}

    async def active_configs() -> list[dict[str, Any]]:
        return [_window_config()]

    monkeypatch.setattr(gateway, "_active_configs", active_configs)
    monkeypatch.setattr(
        tg_module, "trade_connection_allowed", lambda *_a, **_k: False
    )
    _patch_window_gateway(monkeypatch, gateway)
    try:
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())  # noqa: SLF001
    finally:
        gateway._quote_redis.close()

    assert sessions == {}
    assert fake_gateway.stopped is True


async def test_sync_sessions_recovers_simnow_7x24_when_window_reopens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """窗口关闭 → 停止/不启动；窗口恢复后下一个 5s 周期自动重新建连。"""
    gateway = TradeGateway([], dry_run=True)
    state = {"allowed": False}

    async def active_configs() -> list[dict[str, Any]]:
        return [_window_config()]

    monkeypatch.setattr(gateway, "_active_configs", active_configs)
    monkeypatch.setattr(
        tg_module,
        "trade_connection_allowed",
        lambda *_a, **_k: state["allowed"],
    )
    created = _patch_window_gateway(monkeypatch, gateway)
    sessions: dict[int, GatewaySession] = {}
    try:
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())  # noqa: SLF001
        assert sessions == {}
        assert created == []

        state["allowed"] = True
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())  # noqa: SLF001
        assert 318 in sessions
        assert sessions[318].gateway.started is True

        state["allowed"] = False
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())  # noqa: SLF001
        assert 318 not in sessions
        assert created[0].stopped is True

        state["allowed"] = True
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())  # noqa: SLF001
        assert 318 in sessions
        assert len(created) == 2
    finally:
        gateway._quote_redis.close()


# ---- P1-2：启动窗口先订阅再连 CTP ----

class _LiveBus:
    """可动态投递的消息总线替身（模拟 Redis pub/sub，无回放）。"""

    def __init__(self) -> None:
        self._subscribers: dict[str, list[asyncio.Queue[tuple[str, dict[str, Any]]]]] = {}
        self.published: list[tuple[str, dict[str, Any]]] = []

    async def subscribe(self, *channels: str):
        queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()
        for channel in channels:
            self._subscribers.setdefault(channel, []).append(queue)
        try:
            while True:
                yield await queue.get()
        finally:
            for channel in channels:
                if queue in self._subscribers.get(channel, []):
                    self._subscribers[channel].remove(queue)

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        self.published.append((channel, payload))
        for subscriber in list(self._subscribers.get(channel, [])):
            subscriber.put_nowait((channel, payload))

    async def close(self) -> None:
        return None


class _SessionStopGateway:
    session_epoch = 0

    async def stop(self) -> None:
        return None


async def test_order_consumer_starts_before_ctp_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-2：先启动 trade.order 消费者再连接 CTP；启动窗口指令不被丢弃。"""
    gateway = TradeGateway([], dry_run=False)
    events: list[str] = []
    executor = FakeExecutor()

    async def no_prepare(_symbol: str, _account_id: int | None = None) -> None:
        return None

    async def no_refresh(_session: Any) -> None:
        return None

    async def no_lock(_command: Any) -> None:
        return None

    monkeypatch.setattr(gateway, "_ensure_symbol", no_prepare)
    monkeypatch.setattr(gateway, "_refresh_session_orders", no_refresh)
    monkeypatch.setattr(tg_module, "_ensure_not_locked", no_lock)

    # F-82：本用例验证"消费者先于 CTP 连接启动"，不建真实 PG 账号；
    # 出口幂等占位用测试替身放行（占位失败路径由 idempot 专用用例覆盖）。
    async def allow_reserve(_command: Any) -> bool:
        return True

    monkeypatch.setattr(tg_module, "_reserve_order", allow_reserve)
    # F-87：本用例不建真实用户/实例，权限校验用测试替身放行（权限拒绝
    # 路径由 TestOrderPermission 覆盖）。
    async def allow_permission(_command: Any) -> str | None:
        return None

    monkeypatch.setattr(tg_module, "_order_permission_denied", allow_permission)
    monkeypatch.setattr(tg_module, "MessageBus", _LiveBus)

    # 本用例只验"消费者先于 CTP 连接启动"，不验启动预检本身：
    # 打桩预检直接通过并跳过 degraded 状态写 Redis，避免真实 DB/Redis 探测与
    # 失败退避（10s×N）造成慢测；预检失败/恢复路径由专用用例覆盖。
    async def preflight_ok() -> reconcile_status_store_module.StartupPreflight:
        return reconcile_status_store_module.StartupPreflight(ok=True, checked_at=datetime.now(UTC))

    async def no_write_preflight_status(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(tg_module, "_run_startup_preflight", preflight_ok)
    monkeypatch.setattr(reconcile_status_store_module, "write_preflight_status", no_write_preflight_status)

    original_consume = tg_module._consume_orders

    async def marked_consumer(*args: Any, **kwargs: Any) -> None:
        events.append("consumer_start")
        await original_consume(*args, **kwargs)

    monkeypatch.setattr(tg_module, "_consume_orders", marked_consumer)

    session = GatewaySession(
        account_id=7,
        owner_id=None,
        user_id="u",
        gateway=_SessionStopGateway(),
        executor=executor,
        reconciled=True,
        resync_complete=True,
        epoch=0,
    )

    async def fake_sync(
        sessions: dict[int, GatewaySession],
        _instruments: dict[str, Any],
        _tick_provider: Any,
        bus: Any,
    ) -> None:
        # 让已创建的消费任务先订阅（真实 _sync_sessions 首行就是 await DB/CTP）
        await asyncio.sleep(0)
        events.append("sync_start")
        sessions[7] = session
        # 模拟“连接/重启同步尚未完成”的启动窗口内到达的报单
        await bus.publish(
            tg_module.ORDER_CHANNEL,
            _outbox_envelope({**PAYLOAD, "account_id": 7}),
        )
        for _ in range(200):
            if executor.calls:
                break
            await asyncio.sleep(0.01)
        raise RuntimeError("stop-after-startup-window")

    monkeypatch.setattr(gateway, "_sync_sessions", fake_sync)
    with pytest.raises(RuntimeError, match="stop-after-startup-window"):
        await gateway._run()

    assert events.index("consumer_start") < events.index("sync_start")
    assert len(executor.calls) == 1  # 启动窗口的 trade.order 已被消费
    assert executor.calls[0].contract == "rb2701"


# ---- 新 P0-1：resync 门控不得被周期对账绕过 ----


class _FlakyResyncGateway:
    """按顺序返回快照/异常的重连同步网关替身。"""

    def __init__(self, snapshots: list[Any], *, epoch: int = 2) -> None:
        self._snapshots = list(snapshots)
        self.session_epoch = epoch
        self.ready = True
        self.snapshot_calls = 0
        self.restored: list[dict[str, Any]] = []

    async def reconciliation_snapshot(self) -> dict[str, Any]:
        self.snapshot_calls += 1
        item = (
            self._snapshots.pop(0)
            if len(self._snapshots) > 1
            else self._snapshots[0]
        )
        if isinstance(item, Exception):
            raise item
        return item

    def account_snapshot(self) -> dict[str, Any]:
        return {"Available": "100000"}

    def restore_orders(self, rows: list[dict[str, Any]]) -> None:
        self.restored = rows

    def position_snapshot(self) -> list[dict[str, Any]]:
        return []


def _consistent_snapshot(*, contract: str = "rb2701", quantity: str = "2") -> dict[str, Any]:
    """与本地 seed（2 手多仓、今日成交）一致的柜台快照（周期对账会 ok）。"""
    trade_date = datetime.now(_BEIJING).strftime("%Y%m%d")
    return {
        "positions": [
            {
                "InstrumentID": contract,
                "PosiDirection": "2",
                "Position": quantity,
                "TodayPosition": quantity,
                "YdPosition": "0",
            }
        ],
        "orders": [],
        "trades": [
            {
                "OrderRef": "999",
                "InstrumentID": contract,
                "TradeID": "TR-CONSISTENT",
                "Volume": quantity,
                "Price": "3000",
                "Direction": "0",
                "OffsetFlag": "0",
                "TradeDate": trade_date,
                "TradeTime": "10:00:00",
            }
        ],
    }


async def test_failed_resync_blocks_periodic_reconcile_and_protective_stays_armed(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新 P0-1：resync 失败后即使周期对账本可成功，也不得放行新开仓；
    策略保护单必须保持 ARMED（延后而非 REJECTED），等待 resync 重试。"""
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    monkeypatch.setattr(po_service, "database", db)
    await _silence_redis(monkeypatch)
    owner_id, account_id = await _seed_protective(
        db, instance_id="inst-p0-1", quantity="2"
    )
    await _seed_instance_fill(
        db, instance_id="inst-p0-1", quantity="2", account_id=account_id
    )
    fake = _FlakyResyncGateway(
        [TimeoutError("柜台查询超时"), _consistent_snapshot()], epoch=2
    )
    executor = FakeExecutor()
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=fake,
        executor=executor,
        reconciled=False,
        epoch=2,
        resync_complete=False,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    monkeypatch.setattr(
        gateway,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=datetime.now(UTC),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        assert await gateway._resync_session(session) is False  # noqa: SLF001
        assert session.resync_complete is False
        calls_before = fake.snapshot_calls
        # 周期对账（60s）不得查询/放行：resync_complete=False 时直接 fail-closed
        await gateway._reconcile_session(session)  # noqa: SLF001
        assert fake.snapshot_calls == calls_before
        assert session.reconciled is False
        assert session.resync_complete is False
        # 保护单：同步未完成时延后，保持 ARMED（不得 REJECTED）
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()

    assert executor.calls == []
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
    assert row.status == "ARMED"
    assert row.error is None

    # 普通新开仓仍被拒绝
    router = _AccountRouter({account_id: session}, lambda _s, _a=None: asyncio.sleep(0))
    with pytest.raises(RuntimeError, match="对账未通过"):
        await router.execute(
            _payload_to_command(
                {**PAYLOAD, "account_id": account_id, "direction": "LONG", "offset": "OPEN"}
            )
        )
    assert executor.calls == []


async def test_failed_resync_retries_until_success_and_router_allows(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新 P0-1：resync 失败后按退避自动重试；重试成功恢复放行。"""
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    await _silence_redis(monkeypatch)
    monkeypatch.setattr(tg_module, "RESYNC_BACKOFF_SECONDS", 0.01)
    account_id = await _seed_resync_account(db)
    fake = _FlakyResyncGateway(
        [TimeoutError("柜台查询超时"), {"positions": [], "orders": [], "trades": []}],
        epoch=2,
    )
    executor = FakeExecutor()
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=fake,
        executor=executor,
        reconciled=False,
        epoch=2,
        resync_complete=False,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    sessions = {account_id: session}
    try:
        gateway._schedule_resync(account_id, sessions, delay=0)  # noqa: SLF001
        for _ in range(300):
            if session.resync_complete:
                break
            await asyncio.sleep(0.01)
        assert session.resync_complete is True
        assert session.reconciled is True
        router = _AccountRouter(sessions, lambda _s, _a=None: asyncio.sleep(0))
        await router.execute(
            _payload_to_command({**PAYLOAD, "account_id": account_id})
        )
        assert len(executor.calls) == 1
    finally:
        for task in list(gateway._resync_tasks.values()):  # noqa: SLF001
            task.cancel()
        await asyncio.gather(*gateway._resync_tasks.values(), return_exceptions=True)  # noqa: SLF001
        gateway._quote_redis.close()  # noqa: SLF001


class _EpochChangingGateway:
    """第一次同步期间 epoch 变化（模拟同步中再次 READY），随后成功。"""

    def __init__(self) -> None:
        self.session_epoch = 2
        self.ready = True
        self.calls = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def reconciliation_snapshot(self) -> dict[str, Any]:
        self.calls += 1
        if self.calls == 1:
            self.started.set()
            await self.release.wait()
        return {"positions": [], "orders": [], "trades": []}

    def account_snapshot(self) -> dict[str, Any]:
        return {"Available": "100000"}

    def restore_orders(self, _rows: list[dict[str, Any]]) -> None:
        return None

    def position_snapshot(self) -> list[dict[str, Any]]:
        return []


async def test_resync_epoch_change_with_pending_ready_reschedules(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新 P0-1：旧任务因 epoch 变化作废时，合并等待的 READY 必须重新调度。"""
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_resync_account(db)
    fake = _EpochChangingGateway()
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=fake,
        executor=FakeExecutor(),
        reconciled=False,
        epoch=2,
        resync_complete=False,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    sessions = {account_id: session}
    try:
        gateway._schedule_resync(account_id, sessions, delay=0)  # noqa: SLF001
        await asyncio.wait_for(fake.started.wait(), timeout=2)
        # 同步中又收到 READY（epoch 变化）→ 合并等待，旧任务应作废并重跑
        fake.session_epoch = 3
        gateway._schedule_resync(account_id, sessions, delay=0)  # noqa: SLF001
        assert account_id in gateway._resync_pending  # noqa: SLF001
        fake.release.set()
        for _ in range(300):
            if session.resync_complete:
                break
            await asyncio.sleep(0.01)
        assert session.resync_complete is True
        assert session.epoch == 3
        assert fake.calls >= 3  # 首次快照 + 作废 + 重试快照/对账
    finally:
        for task in list(gateway._resync_tasks.values()):  # noqa: SLF001
            task.cancel()
        await asyncio.gather(*gateway._resync_tasks.values(), return_exceptions=True)  # noqa: SLF001
        gateway._quote_redis.close()  # noqa: SLF001


# ---- 新 P0-2：保护单参数重启恢复 ----


async def test_restart_restores_protective_params_and_fill_creates_brackets(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新 P0-2：挂单时保护参数落库；网关重启后从 PG 恢复并随成交重建 OCO。"""
    from futures_trading.trading.application import order_projection as order_projection_module

    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(order_projection_module, "database", db)
    monkeypatch.setattr(fill_writer_module, "database", db)
    monkeypatch.setattr(po_service, "database", db)
    account_id, _user = await _seed_manual_account(db)
    await order_projection_module.persist_order_record(
        {
            "order_id": "o-p0-2",
            "idempotency_key": "fill:o-p0-2",
            "account_id": account_id,
            "instance_id": "manual",
            "contract": "rb2701",
            "symbol": "rb",
            "direction": "LONG",
            "offset": "OPEN",
            "quantity": "2",
            "price_type": "LIMIT",
            "limit_price": "3067",
            "status": "SUBMITTED",
            "filled_quantity": "0",
            "order_ref": "777",
            "front_id": 11,
            "session_id": 22,
            "stop_loss_price": "2950",
            "take_profit_price": "3150",
            "trailing_mode": "TICKS",
            "trail_distance": "5",
        }
    )

    # “重启”：新建适配器，从 PG 恢复活动订单及其保护参数
    fill_bus = FakeBus()
    gateway = _offline_gateway(_ScopedBus(fill_bus, account_id), monkeypatch)
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=gateway,
        executor=None,
        epoch=0,
    )
    holder = TradeGateway([], dry_run=True)
    try:
        await holder._refresh_session_orders(session)  # noqa: SLF001
        assert gateway._protective["o-p0-2"]["stop_loss_price"] == Decimal("2950")  # noqa: SLF001
        assert gateway._protective["o-p0-2"]["take_profit_price"] == Decimal("3150")  # noqa: SLF001
        assert gateway._protective["o-p0-2"]["trailing_mode"] == "TICKS"  # noqa: SLF001
        assert gateway._protective["o-p0-2"]["trail_distance"] == Decimal("5")  # noqa: SLF001

        await gateway._on_trade(  # noqa: SLF001
            {
                "OrderRef": "777",
                "InstrumentID": "rb2701",
                "Volume": "2",
                "Price": "3067",
                "TradeID": "P0-2-T1",
                "TradeDate": datetime.now(_BEIJING).strftime("%Y%m%d"),
                "TradeTime": "10:00:00",
                "Direction": "0",
                "OffsetFlag": "0",
            }
        )
    finally:
        holder._quote_redis.close()  # noqa: SLF001

    fills = [payload for channel, payload in fill_bus.published if channel == "trade.fill"]
    assert len(fills) == 1
    assert Decimal(fills[0]["stop_loss_price"]) == Decimal("2950")
    assert Decimal(fills[0]["take_profit_price"]) == Decimal("3150")
    assert fills[0]["trailing_mode"] == "TICKS"
    assert Decimal(fills[0]["trail_distance"]) == Decimal("5")
    assert await FillWriter().persist(fills[0]) is True
    async with db.session() as db_session:
        rows = (
            await db_session.execute(
                select(models.ProtectiveOrder).where(
                    models.ProtectiveOrder.account_id == account_id
                )
            )
        ).scalars().all()
    assert {row.kind for row in rows} == {"STOP_LOSS", "TAKE_PROFIT"}
    assert {row.quantity for row in rows} == {Decimal("2")}
    assert {row.status for row in rows} == {"ARMED"}


# ---- 新 P1-5 / P1-6：保护单部分成交与 tick 传递 ----


class _ScriptedExecutor:
    """按脚本返回成交/抛异常的保护单执行器替身。

    ``db`` 传入时模拟 FillWriter 把成交落库（P0-B 以 DB 成交投影为准）；
    ``query_status`` 用于模拟撤单后仍然活动的残留订单。
    """

    def __init__(
        self,
        script: list[Any],
        *,
        db: Database | None = None,
        query_status: str | None = None,
        cancel_error: Exception | None = None,
    ) -> None:
        self.script = list(script)
        self.calls: list[tuple[OrderCommand, Tick | None]] = []
        self._db = db
        self._query_status = query_status
        self._cancel_error = cancel_error
        self._seq = 0
        self.cancelled: list[str] = []

    def cancel(self, order_id: str) -> None:
        self.cancelled.append(order_id)
        if self._cancel_error is not None:
            raise self._cancel_error

    def query(self, order_id: str) -> Any:  # noqa: ARG002 - 协议签名
        if self._query_status is None:
            return None

        class _Status:
            status = self._query_status

        return _Status()

    async def execute(self, command: OrderCommand, tick: Tick | None = None) -> Any:
        from futures_trading.trading.application.execution import ExecutionResult

        self.calls.append((command, tick))
        item = self.script.pop(0) if self.script else command.quantity
        if isinstance(item, Exception):
            raise item
        if isinstance(item, ExecutionResult):
            result = item
        else:
            filled = min(Decimal(str(item)), Decimal(str(command.quantity)))
            result = ExecutionResult(
                requested=command.quantity,
                filled=Quantity(filled),
                remaining=Quantity(Decimal(str(command.quantity)) - filled),
                attempts=1,
                avg_price=Decimal("2990"),
                completed=filled >= Decimal(str(command.quantity)),
            )
        if self._db is not None and result.filled > 0:
            self._seq += 1
            await _persist_simulated_protective_fill(
                self._db, command, result.filled, seq=self._seq
            )
        return result


async def test_protective_partial_fill_rearms_remaining_until_fully_closed(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新 P1-5：保护单部分成交不得标 FILLED；剩余量重新 ARMED 继续保护。"""
    monkeypatch.setattr(po_service, "database", db)
    monkeypatch.setattr(tg_module, "database", db)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    executor = _ScriptedExecutor(["1", "1"], db=db)
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway(),
        executor=executor,
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    monkeypatch.setattr(
        gateway,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=datetime.now(UTC),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
        async with db.session() as db_session:
            row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
        assert row.status == "ARMED"
        assert row.quantity == Decimal("1")
        assert "部分成交" in str(row.error)

        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()

    assert len(executor.calls) == 2
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
    assert row.status == "FILLED"
    assert row.executed_order_id == "protective-po-w1-09"


async def test_protective_plan_failure_keeps_remaining_armed_and_records_error(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新 P1-5：分批计划中途失败要分别记录；已成交部分不能让剩余仓位裸奔。"""
    monkeypatch.setattr(po_service, "database", db)
    monkeypatch.setattr(tg_module, "database", db)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    executor = _ScriptedExecutor(["1", RuntimeError("平昨柜台拒单")], db=db)
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway(today=1, yesterday=1, total=2),
        executor=executor,
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    monkeypatch.setattr(
        gateway,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=datetime.now(UTC),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()

    assert [call[0].offset for call in executor.calls] == [
        Offset.CLOSE_TODAY,
        Offset.CLOSE_YESTERDAY,
    ]
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
    assert row.status == "ARMED"
    assert row.quantity == Decimal("1")
    assert "CLOSE_YESTERDAY" in str(row.error)
    assert "平昨柜台拒单" in str(row.error)


async def test_protective_execution_receives_trigger_tick(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新 P1-6：触发时的 tick 必须传给执行器（MARKET→LIMIT 追价，不发裸市价）。"""
    monkeypatch.setattr(po_service, "database", db)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    executor = _ScriptedExecutor(["2"], db=db)
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway(),
        executor=executor,
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    monkeypatch.setattr(
        gateway,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=datetime.now(UTC),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    assert len(executor.calls) == 1
    command, tick = executor.calls[0]
    assert command.price_type is PriceType.MARKET
    assert tick is not None
    assert tick.last_price == Decimal("2990")


async def test_protective_stale_tick_defers_without_submitting(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新 P1-6：行情快照过期时不得发单（继续 ARMED），避免裸 MARKET 被拒。"""
    monkeypatch.setattr(po_service, "database", db)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    executor = _ScriptedExecutor(["2"])
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway(),
        executor=executor,
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    stale_ts = datetime.now(UTC) - timedelta(
        seconds=tg_module.PROTECTIVE_TICK_MAX_AGE_SECONDS + 10
    )
    monkeypatch.setattr(
        gateway,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=stale_ts,
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    assert executor.calls == []
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
    assert row.status == "ARMED"


async def test_periodic_reconcile_never_advances_epoch_without_resync() -> None:
    """新 P0-1：周期对账不得自行推进 epoch（绕过多账号/多会话重连同步）。"""
    fake = _FlakyResyncGateway([{"positions": [], "orders": [], "trades": []}], epoch=2)
    session = GatewaySession(
        account_id=7,
        owner_id=None,
        user_id="u",
        gateway=fake,
        executor=FakeExecutor(),
        reconciled=False,
        epoch=1,
        resync_complete=False,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._reconcile_session(session)  # noqa: SLF001
    finally:
        gateway._quote_redis.close()  # noqa: SLF001
    assert session.epoch == 1
    assert session.reconciled is False
    assert session.resync_complete is False
    assert fake.snapshot_calls == 0


async def test_sync_sessions_reschedules_incomplete_resync(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新 P0-1：周期会话同步发现 resync_complete=False 且无任务时重新发起。"""
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_resync_account(db)
    fake = _FlakyResyncGateway(
        [{"positions": [], "orders": [], "trades": []}], epoch=2
    )
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=fake,
        executor=FakeExecutor(),
        reconciled=False,
        epoch=2,
        resync_complete=False,
        active=True,
    )
    sessions = {account_id: session}
    gateway = TradeGateway([], dry_run=True)

    async def active_configs() -> list[dict[str, Any]]:
        return [
            {
                "account_id": account_id,
                "owner_id": None,
                "user_id": "resync-user",
                "broker_id": "9999",
                "password": "x",
                "app_id": "",
                "auth_code": "",
                "md_front": "tcp://a",
                "trade_front": "tcp://a",
            }
        ]

    monkeypatch.setattr(gateway, "_active_configs", active_configs)
    # 本用例验证 resync 重排，不验证窗口门控；固定为允许，避免依赖真实时钟。
    monkeypatch.setattr(tg_module, "trade_connection_allowed", lambda *_a, **_k: True)
    try:
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())  # noqa: SLF001
        task = gateway._resync_tasks.get(account_id)  # noqa: SLF001
        assert task is not None
        await task
        assert session.resync_complete is True
        assert session.reconciled is True
    finally:
        for task in list(gateway._resync_tasks.values()):  # noqa: SLF001
            task.cancel()
        await asyncio.gather(*gateway._resync_tasks.values(), return_exceptions=True)  # noqa: SLF001
        gateway._quote_redis.close()  # noqa: SLF001


def test_order_submit_record_persists_protective_params(monkeypatch: pytest.MonkeyPatch) -> None:
    """新 P0-2：提交投影必须携带保护单参数（供 order 表落库）。"""
    gateway = _offline_gateway(FakeBus(), monkeypatch)
    records: list[dict[str, Any]] = []
    gateway._record_sink = records.append  # noqa: SLF001
    command = _payload_to_command(
        {
            **PAYLOAD,
            "account_id": 7,
            "stop_loss_price": "2950",
            "take_profit_price": "3150",
            "trailing_mode": "TICKS",
            "trail_distance": "5",
        }
    )
    gateway.submit(command)
    assert len(records) == 1
    assert Decimal(records[0]["stop_loss_price"]) == Decimal("2950")
    assert Decimal(records[0]["take_profit_price"]) == Decimal("3150")
    assert records[0]["trailing_mode"] == "TICKS"
    assert Decimal(records[0]["trail_distance"]) == Decimal("5")


# ---- 本批复审修复：P0-1 / P1-1 / P1-3 / P1-4 / P1-6 / P1-8 / P2 ----


def test_tick_stale_uses_local_time_for_naive_beijing_tick() -> None:
    """P0-1：生产 tick 是 naive 北京时间，不得按 UTC 比较（固定差 8 小时）。"""
    gateway = TradeGateway([], dry_run=True)

    def tick(ts: datetime) -> Tick:
        return Tick(
            symbol="rb",
            ts=ts,
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        )

    try:
        # 当前 naive 北京时间：不过期
        assert gateway._tick_stale(tick(datetime.now())) is False  # noqa: SLF001
        # 5 分钟前 naive 北京时间：过期
        assert (
            gateway._tick_stale(tick(datetime.now() - timedelta(minutes=5))) is True
        )  # noqa: SLF001
        # aware UTC 仍按真实时刻正确判断
        assert gateway._tick_stale(tick(datetime.now(UTC))) is False  # noqa: SLF001
        assert (
            gateway._tick_stale(tick(datetime.now(UTC) - timedelta(minutes=5))) is True
        )  # noqa: SLF001
    finally:
        gateway._quote_redis.close()  # noqa: SLF001


async def test_account_router_missing_resync_flag_fails_closed() -> None:
    """P2：resync_complete 字段缺失时按 False fail-closed，不得默认放行。"""
    session = _RouterSession(7)
    del session.resync_complete
    router = _AccountRouter({7: session}, lambda _s, _a=None: asyncio.sleep(0))
    with pytest.raises(RuntimeError, match="重启同步未完成"):
        await router.execute(_payload_to_command({**PAYLOAD, "account_id": 7}))
    assert session.executed == []


class _RecordingLogger:
    def __init__(self) -> None:
        self.infos: list[str] = []
        self.errors: list[str] = []

    def info(self, message: str, *args: Any) -> None:
        self.infos.append(message % args if args else message)

    def warning(self, _message: str, *_args: Any) -> None:
        return None

    def error(self, message: str, *args: Any) -> None:
        self.errors.append(message % args if args else message)

    def exception(self, message: str, *args: Any) -> None:
        self.errors.append(message % args if args else message)

    def log(self, _level: int, message: str, *args: Any) -> None:
        self.infos.append(message % args if args else message)


async def test_resync_stall_alert_is_written_once_and_logs_are_throttled(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-1：resync 持续失败超过阈值写 P0 风险事件；等待日志限频。"""
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(po_service, "database", db)
    owner_id, account_id = await _seed_protective(
        db, instance_id="inst-stall", quantity="2"
    )
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway(),
        executor=FakeExecutor(),
        reconciled=False,
        resync_complete=False,
        active=True,
    )
    session.resync_failed_since = time.monotonic() - tg_module.RESYNC_STALL_ALERT_SECONDS - 1
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    recorder = _RecordingLogger()
    monkeypatch.setattr(gateway, "logger", recorder)
    monkeypatch.setattr(
        gateway,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=datetime.now(),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()  # noqa: SLF001

    waits = [message for message in recorder.infos if "等待会话同步完成" in message]
    assert len(waits) == 1  # 60s 内不重复刷日志
    async with db.session() as db_session:
        events = (
            await db_session.execute(
                select(models.RiskEvent).where(models.RiskEvent.rule == "RESYNC_STALLED")
            )
        ).scalars().all()
    assert len(events) == 1
    assert events[0].severity == "P0"
    assert str(account_id) in str(events[0].detail.get("account_id"))


async def test_protective_unconfirmed_zero_fill_rearms_and_records_risk_event(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-3：撤单未确认/零成交不得直接 REJECTED；保留 ARMED 并写风险事件。"""
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(po_service, "database", db)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    executor = _ScriptedExecutor(
        [RuntimeError("撤单未确认")],
    )
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway(),
        executor=executor,
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    monkeypatch.setattr(
        gateway,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=datetime.now(),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()  # noqa: SLF001

    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
        events = (
            await db_session.execute(
                select(models.RiskEvent).where(
                    models.RiskEvent.rule == "PROTECTIVE_ORDER_UNCONFIRMED"
                )
            )
        ).scalars().all()
    assert row.status == "ARMED"
    assert row.quantity == Decimal("2")
    assert "继续保护" in str(row.error)
    assert len(events) == 1


async def test_protective_zero_fill_incomplete_rearms_instead_of_rejecting(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-3：撤单未确认/未成交（completed=False、filled=0）不得直接 REJECTED。"""
    from futures_trading.trading.application.execution import ExecutionResult

    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(po_service, "database", db)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    executor = _ScriptedExecutor(
        [
            ExecutionResult(
                requested=Quantity(Decimal("2")),
                filled=Quantity(Decimal("0")),
                remaining=Quantity(Decimal("2")),
                attempts=1,
                avg_price=None,
                completed=False,  # 撤单未确认/未成交
            )
        ]
    )
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway(),
        executor=executor,
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    monkeypatch.setattr(
        gateway,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=datetime.now(),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()  # noqa: SLF001

    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
        events = (
            await db_session.execute(
                select(models.RiskEvent).where(
                    models.RiskEvent.rule == "PROTECTIVE_ORDER_UNCONFIRMED"
                )
            )
        ).scalars().all()
    assert row.status == "ARMED"
    assert row.quantity == Decimal("2")
    assert "继续保护" in str(row.error)
    assert len(events) == 1


async def test_protective_explicit_counter_rejection_marks_rejected(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-3：只有柜台明确拒单（rejected=True 且零成交）才置 REJECTED。"""
    from futures_trading.trading.application.execution import ExecutionResult

    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(po_service, "database", db)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    executor = _ScriptedExecutor(
        [
            ExecutionResult(
                requested=Quantity(Decimal("2")),
                filled=Quantity(Decimal("0")),
                remaining=Quantity(Decimal("2")),
                attempts=1,
                avg_price=None,
                completed=False,
                rejected=True,
            )
        ]
    )
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway(),
        executor=executor,
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    monkeypatch.setattr(
        gateway,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=datetime.now(),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()  # noqa: SLF001

    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
        events = (
            await db_session.execute(
                select(models.RiskEvent).where(
                    models.RiskEvent.rule == "PROTECTIVE_ORDER_REJECTED"
                )
            )
        ).scalars().all()
    assert row.status == "REJECTED"
    assert len(events) == 1


class _SequenceProtectiveGateway:
    """position_snapshot 按调用顺序返回不同持仓（用于执行前后对比）。"""

    ready = True

    def __init__(self, totals: list[str]) -> None:
        self._totals = list(totals)
        self.calls = 0

    def position_snapshot(self) -> list[dict[str, Any]]:
        index = min(self.calls, len(self._totals) - 1)
        self.calls += 1
        total = self._totals[index]
        if Decimal(total) <= 0:
            return []
        return [
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": total,
                "TodayPosition": total,
                "YdPosition": "0",
            }
        ]


async def test_protective_execution_uses_own_fill_when_other_batch_closes(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-B：其它批次同时平仓放大持仓差，不得把本单误判为全部成交。"""
    monkeypatch.setattr(po_service, "database", db)
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(tg_module, "PROTECTIVE_FILL_PROJECTION_WAIT_SECONDS", 0.05)
    owner_id, account_id = await _seed_protective(db, quantity="3")
    # 执行前总持仓 5（本单 3 + 其它批次 2）；执行期间本单成交 1 手、
    # 其它批次平掉 2 手 → 持仓差为 3，旧逻辑会把本单误算成 3 手全平。
    executor = _ScriptedExecutor(["1"], db=db)
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_SequenceProtectiveGateway(["5", "2"]),
        executor=executor,
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    monkeypatch.setattr(
        gateway,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=datetime.now(),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()  # noqa: SLF001

    assert len(executor.calls) == 1
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
    assert row.status == "ARMED"
    # 本单成交 1 手 → 剩余 2 手，再与当前总持仓 2 手取小。
    assert row.quantity == Decimal("2")


async def test_protective_execution_uses_own_fill_when_other_batch_opens(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-B：其它批次同时开仓掩盖持仓差，本单剩余量仍按本单成交计算。"""
    monkeypatch.setattr(po_service, "database", db)
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(tg_module, "PROTECTIVE_FILL_PROJECTION_WAIT_SECONDS", 0.05)
    owner_id, account_id = await _seed_protective(db, quantity="3")
    # 执行前总持仓 3；本单成交 1、其它批次新开 3 → 执行后总持仓 5。
    executor = _ScriptedExecutor(["1"], db=db)
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_SequenceProtectiveGateway(["3", "5"]),
        executor=executor,
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    monkeypatch.setattr(
        gateway,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=datetime.now(),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()  # noqa: SLF001

    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
    assert row.status == "ARMED"
    assert row.quantity == Decimal("2")


async def test_protective_execution_holds_executing_when_fill_projection_incomplete(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-B：执行器报成交但成交投影未落库时，不得按持仓差补量或 rearm。"""
    monkeypatch.setattr(po_service, "database", db)
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(tg_module, "PROTECTIVE_FILL_PROJECTION_WAIT_SECONDS", 0.05)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    # 执行器报 2 手成交，但没有任何成交投影落库；持仓从 2 → 0。
    executor = _ScriptedExecutor(["2"])
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_SequenceProtectiveGateway(["2", "0"]),
        executor=executor,
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    monkeypatch.setattr(
        gateway,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=datetime.now(),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()  # noqa: SLF001

    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
        events = (
            await db_session.execute(
                select(models.RiskEvent).where(
                    models.RiskEvent.rule == "PROTECTIVE_ORDER_UNVERIFIED"
                )
            )
        ).scalars().all()
    assert row.status == "EXECUTING"
    assert row.quantity == Decimal("2")
    assert len(events) == 1
    assert events[0].severity == "P0"


async def test_protective_rearm_blocked_when_residual_order_cancel_unconfirmed(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-C：撤单未确认 + 残留活动订单时保持 EXECUTING，不重复平仓。"""
    monkeypatch.setattr(po_service, "database", db)
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(tg_module, "PROTECTIVE_FILL_PROJECTION_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(tg_module, "PROTECTIVE_CANCEL_CONFIRM_SECONDS", 0.1)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    await _seed_residual_order(
        db, account_id=account_id, protective_id="po-w1-09", status="SUBMITTED"
    )
    # 本单成交 1 手；撤单接口调用成功但订单一直显示 SUBMITTED（未确认）。
    executor = _ScriptedExecutor(["1"], db=db, query_status="SUBMITTED")
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway(),
        executor=executor,
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    monkeypatch.setattr(
        gateway,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=datetime.now(),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
        calls_after_first = len(executor.calls)
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()  # noqa: SLF001

    assert len(executor.cancelled) == 1
    assert calls_after_first == 1
    assert len(executor.calls) == 1  # 第二次 tick 不得重复平仓
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
        events = (
            await db_session.execute(
                select(models.RiskEvent).where(
                    models.RiskEvent.rule == "PROTECTIVE_REARM_BLOCKED"
                )
            )
        ).scalars().all()
    assert row.status == "EXECUTING"
    assert len(events) == 1
    assert events[0].severity == "P0"


async def test_protective_rearm_cooldown_prevents_per_second_retry(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-C：零成交 rearm 后有冷却，下一 tick 不会每秒重复发单。"""
    from futures_trading.trading.application.execution import ExecutionResult

    monkeypatch.setattr(po_service, "database", db)
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(tg_module, "PROTECTIVE_REARM_COOLDOWN_SECONDS", 30.0)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    executor = _ScriptedExecutor(
        [
            ExecutionResult(
                requested=Quantity(Decimal("2")),
                filled=Quantity(Decimal("0")),
                remaining=Quantity(Decimal("2")),
                attempts=1,
                avg_price=None,
                completed=False,
            )
        ]
    )
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway(),
        executor=executor,
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    monkeypatch.setattr(
        gateway,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=datetime.now(),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()  # noqa: SLF001

    assert len(executor.calls) == 1
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
    assert row.status == "ARMED"
    assert row.quantity == Decimal("2")


async def test_protective_rearm_exhausted_keeps_executing_and_writes_p0(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-C：连续零成交达到最大重试后保持 EXECUTING + P0，不再自动 rearm。"""
    from futures_trading.trading.application.execution import ExecutionResult

    monkeypatch.setattr(po_service, "database", db)
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(tg_module, "PROTECTIVE_REARM_COOLDOWN_SECONDS", 0.0)
    monkeypatch.setattr(tg_module, "PROTECTIVE_REARM_MAX_ATTEMPTS", 2)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    zero = ExecutionResult(
        requested=Quantity(Decimal("2")),
        filled=Quantity(Decimal("0")),
        remaining=Quantity(Decimal("2")),
        attempts=1,
        avg_price=None,
        completed=False,
    )
    executor = _ScriptedExecutor([zero, zero, zero])
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway(),
        executor=executor,
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    monkeypatch.setattr(
        gateway,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=datetime.now(),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()  # noqa: SLF001

    assert len(executor.calls) == 3
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
        events = (
            await db_session.execute(
                select(models.RiskEvent).where(
                    models.RiskEvent.rule == "PROTECTIVE_REARM_EXHAUSTED"
                )
            )
        ).scalars().all()
    assert row.status == "EXECUTING"
    assert len(events) == 1
    assert events[0].severity == "P0"


async def _seed_stuck_protective(
    db: Database,
    *,
    status: str,
    quantity: str = "2",
    parent_order_id: str | None = None,
) -> tuple[int, int]:
    owner_id, account_id = await _seed_protective(
        db, quantity=quantity, parent_order_id=parent_order_id
    )
    async with db.session() as session:
        row = (await session.execute(select(models.ProtectiveOrder))).scalars().one()
        row.status = status
        row.triggered_at = datetime.now(UTC)
    return owner_id, account_id


async def test_restart_recovers_executing_protective_to_armed_by_position(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-4：崩溃后停在 EXECUTING 的保护单按本单剩余量恢复为 ARMED。"""
    monkeypatch.setattr(po_service, "database", db)
    monkeypatch.setattr(tg_module, "database", db)
    owner_id, account_id = await _seed_stuck_protective(
        db, status="EXECUTING", quantity="2", parent_order_id="parent-recover"
    )
    await _seed_parent_fill(
        db,
        account_id=account_id,
        order_id="parent-recover",
        quantity="2",
        filled="2",
    )
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway(total="1", today="1"),
        executor=FakeExecutor(),
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._recover_protective_orders(session)  # noqa: SLF001
    finally:
        gateway._quote_redis.close()  # noqa: SLF001
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
    assert row.status == "ARMED"
    assert row.quantity == Decimal("1")
    assert "重启恢复" in str(row.error)


async def test_restart_recovery_uses_parent_remaining_not_total_position(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-A：多批次同合约同方向，恢复数量必须=父单累计成交-本单已平量。"""
    monkeypatch.setattr(po_service, "database", db)
    monkeypatch.setattr(tg_module, "database", db)
    owner_id, account_id = await _seed_stuck_protective(
        db, status="EXECUTING", quantity="6", parent_order_id="parent-a"
    )
    # 父单 6 手；本保护单已平 2 手；另有同合约同方向批次 4 手。
    await _seed_parent_fill(
        db, account_id=account_id, order_id="parent-a", quantity="6", filled="6"
    )
    await _seed_parent_fill(
        db, account_id=account_id, order_id="other-batch", quantity="4", filled="4"
    )
    await _seed_protective_close(
        db, account_id=account_id, protective_id="po-w1-09", quantity="2"
    )
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        # 总持仓 8（本单剩余 4 + 其它批次 4）；旧逻辑会按 min(8, 6)=6 rearm。
        gateway=_ProtectiveGateway(total="8", today="8"),
        executor=FakeExecutor(),
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._recover_protective_orders(session)  # noqa: SLF001
    finally:
        gateway._quote_redis.close()  # noqa: SLF001
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
    assert row.status == "ARMED"
    assert row.quantity == Decimal("4")  # 6 - 2，不得回到原量 6
    assert "父单剩余 4" in str(row.error)


async def test_restart_recovery_without_parent_keeps_executing_and_writes_p0(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-A：无父单无法确认本单剩余量时保持 EXECUTING + P0，不自动 rearm。"""
    monkeypatch.setattr(po_service, "database", db)
    monkeypatch.setattr(tg_module, "database", db)
    owner_id, account_id = await _seed_stuck_protective(
        db, status="EXECUTING", quantity="2"
    )
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway(total="2", today="2"),
        executor=FakeExecutor(),
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._recover_protective_orders(session)  # noqa: SLF001
    finally:
        gateway._quote_redis.close()  # noqa: SLF001
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
        events = (
            await db_session.execute(
                select(models.RiskEvent).where(
                    models.RiskEvent.rule == "PROTECTIVE_RECOVERY_UNVERIFIED"
                )
            )
        ).scalars().all()
    assert row.status == "EXECUTING"
    assert row.quantity == Decimal("2")
    assert len(events) == 1
    assert events[0].severity == "P0"


async def test_restart_recovery_with_incomplete_trade_projection_keeps_executing(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-A：父单成交投影不完整时保持 EXECUTING + P0，不按总持仓 rearm。"""
    monkeypatch.setattr(po_service, "database", db)
    monkeypatch.setattr(tg_module, "database", db)
    owner_id, account_id = await _seed_stuck_protective(
        db, status="EXECUTING", quantity="6", parent_order_id="parent-incomplete"
    )
    # 订单表 filled=6，但成交投影只有 3 手（补拉缺失）。
    await _seed_parent_fill(
        db,
        account_id=account_id,
        order_id="parent-incomplete",
        quantity="6",
        filled="3",
    )
    async with db.session() as session:
        parent = (
            await session.execute(
                select(models.Order).where(
                    models.Order.order_id == "parent-incomplete"
                )
            )
        ).scalars().one()
        parent.filled_quantity = Decimal("6")
        parent.status = "PARTIAL"
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway(total="6", today="6"),
        executor=FakeExecutor(),
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._recover_protective_orders(session)  # noqa: SLF001
    finally:
        gateway._quote_redis.close()  # noqa: SLF001
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
        events = (
            await db_session.execute(
                select(models.RiskEvent).where(
                    models.RiskEvent.rule == "PROTECTIVE_RECOVERY_UNVERIFIED"
                )
            )
        ).scalars().all()
    assert row.status == "EXECUTING"
    assert row.quantity == Decimal("6")
    assert len(events) == 1
    assert events[0].severity == "P0"


async def test_restart_marks_triggered_protective_without_position_filled(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-4：崩溃后停在 TRIGGERED 且已无持仓的保护单明确置 FILLED。"""
    monkeypatch.setattr(po_service, "database", db)
    owner_id, account_id = await _seed_stuck_protective(
        db, status="TRIGGERED", quantity="2"
    )
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway(total="0", today="0"),
        executor=FakeExecutor(),
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._recover_protective_orders(session)  # noqa: SLF001
    finally:
        gateway._quote_redis.close()  # noqa: SLF001
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
    assert row.status == "FILLED"
    assert "重启恢复" in str(row.error)


async def test_reactivated_account_triggers_resync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-6：inactive→active 必须作废旧对账结论并重新调度 resync（W2-12）。

    resync 成功后调用 ``_reconcile_session``，同轮执行柜台 flat 保护单 sweep
    （F-10-P1-C 的重新激活覆盖，无需额外 retained 周期轮询）。
    """
    gateway = TradeGateway([], dry_run=True)
    session = GatewaySession(
        account_id=7,
        owner_id=None,
        user_id="u",
        gateway=_SessionStopGateway(),
        executor=FakeExecutor(),
        reconciled=True,
        resync_complete=True,
        active=False,
        epoch=2,
    )
    sessions = {7: session}
    calls: list[tuple[int, float]] = []

    def fake_schedule(account_id: int, _sessions: dict[int, GatewaySession], *, delay: float = 0.0) -> None:
        calls.append((account_id, delay))

    async def active_configs() -> list[dict[str, Any]]:
        return [
            {
                "account_id": 7,
                "owner_id": None,
                "user_id": "u",
                "broker_id": "9999",
                "password": "x",
                "app_id": "",
                "auth_code": "",
                "md_front": "tcp://a",
                "trade_front": "tcp://a",
            }
        ]

    monkeypatch.setattr(gateway, "_schedule_resync", fake_schedule)
    monkeypatch.setattr(gateway, "_active_configs", active_configs)
    try:
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())  # noqa: SLF001
    finally:
        gateway._quote_redis.close()  # noqa: SLF001

    assert session.active is True
    assert session.reconciled is False
    assert session.resync_complete is False
    assert len(calls) == 1 and calls[0][0] == 7


async def test_three_consecutive_restarts_keep_trades_idempotent(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W2-11：连续 3 次重启（epoch 递增）补拉同一快照，行数/trade_id 不重复。"""
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_resync_account(db)
    gateway = TradeGateway([], dry_run=True)
    fake = _ResyncGateway(_broker_snapshot(), epoch=1)
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=fake,
        executor=None,
        reconciled=True,
        epoch=1,
    )
    try:
        for epoch in (2, 3, 4):
            fake.session_epoch = epoch
            assert await gateway._resync_session(session) is True  # noqa: SLF001
            assert session.resync_complete is True
            assert session.reconciled is True
            assert session.epoch == epoch
            async with db.session() as db_session:
                trade_count = (
                    await db_session.execute(select(func.count()).select_from(models.Trade))
                ).scalar_one()
                order_count = (
                    await db_session.execute(select(func.count()).select_from(models.Order))
                ).scalar_one()
            assert trade_count == 1
            assert order_count == 1
        async with db.session() as db_session:
            trade_ids = (
                (await db_session.execute(select(models.Trade.trade_id))).scalars().all()
            )
        assert trade_ids == ["TR-1"]
    finally:
        gateway._quote_redis.close()  # noqa: SLF001


async def test_account_switch_a_b_a_isolated_and_completes_within_180s(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W2-12：A→B→A 切换各触发 resync；A/B 数据不串，单测模拟耗时 <180s。"""
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    await _silence_redis(monkeypatch)
    a_id = await _seed_resync_account(db, user_id="user-a", trade_front="tcp://a")
    b_id = await _seed_resync_account(db, user_id="user-b", trade_front="tcp://b")
    fake_a = _ResyncGateway(_account_snapshot(order_ref="101", trade_id="TR-A"), epoch=1)
    fake_b = _ResyncGateway(_account_snapshot(order_ref="201", trade_id="TR-B"), epoch=1)
    now = asyncio.get_running_loop().time()
    session_a = GatewaySession(
        account_id=a_id,
        owner_id=None,
        user_id="user-a",
        gateway=fake_a,
        executor=FakeExecutor(),
        active=True,
        resync_complete=True,
        reconciled=True,
        epoch=1,
    )
    session_b = GatewaySession(
        account_id=b_id,
        owner_id=None,
        user_id="user-b",
        gateway=fake_b,
        executor=FakeExecutor(),
        active=False,
        deactivated_at=now,
        resync_complete=False,
        reconciled=False,
        epoch=1,
    )
    sessions = {a_id: session_a, b_id: session_b}
    gateway = TradeGateway([], dry_run=True)
    active: list[int] = [b_id]

    def config(account_id: int, user_id: str, front: str) -> dict[str, Any]:
        return {
            "account_id": account_id,
            "owner_id": None,
            "user_id": user_id,
            "broker_id": "9999",
            "password": "x",
            "app_id": "",
            "auth_code": "",
            "md_front": "tcp://a",
            "trade_front": front,
        }

    async def active_configs() -> list[dict[str, Any]]:
        return [
            config(a_id, "user-a", "tcp://a") if item == a_id else config(b_id, "user-b", "tcp://b")
            for item in active
        ]

    monkeypatch.setattr(gateway, "_active_configs", active_configs)
    # 本用例验证 A→B→A 切换，不验证窗口门控；固定为允许，避免依赖真实时钟。
    monkeypatch.setattr(tg_module, "trade_connection_allowed", lambda *_a, **_k: True)
    started = time.monotonic()
    try:
        # A → B：A 进入 drain，B 重新激活并补拉
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())  # noqa: SLF001
        await _wait_until(
            lambda: session_b.resync_complete and not gateway._resync_tasks  # noqa: SLF001
        )
        assert session_a.active is False
        assert a_id in sessions  # drain 窗口内保留旧会话
        # B → A：B 进入 drain，A 重新激活并补拉
        active[:] = [a_id]
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())  # noqa: SLF001
        await _wait_until(
            lambda: session_a.resync_complete and not gateway._resync_tasks  # noqa: SLF001
        )
        elapsed = time.monotonic() - started
        assert elapsed < 180.0
        assert session_a.active is True
        assert session_b.active is False
        assert a_id in sessions and b_id in sessions
        async with db.session() as db_session:
            trades = (
                (await db_session.execute(select(models.Trade).order_by(models.Trade.id)))
                .scalars()
                .all()
            )
            orders = (await db_session.execute(select(models.Order))).scalars().all()
        # A/B 各自一行，同 trade_id 也不跨账号合并
        assert {(int(row.account_id), row.trade_id) for row in trades} == {
            (a_id, "TR-A"),
            (b_id, "TR-B"),
        }
        assert {int(row.account_id) for row in orders} == {a_id, b_id}
        # A 的查询口径只看到 A 的成交
        assert [row.trade_id for row in trades if int(row.account_id) == a_id] == ["TR-A"]
    finally:
        for task in list(gateway._resync_tasks.values()):  # noqa: SLF001
            task.cancel()
        await asyncio.gather(
            *gateway._resync_tasks.values(), return_exceptions=True  # noqa: SLF001
        )
        gateway._quote_redis.close()  # noqa: SLF001


async def test_draining_account_delayed_fill_persists_to_old_account(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W2-12：账号停用 drain 窗口内到达的延迟成交仍写入旧账号。"""
    monkeypatch.setattr(fill_writer_module, "database", db)
    monkeypatch.setattr(po_service, "database", db)
    a_id = await _seed_resync_account(db)
    session = GatewaySession(
        account_id=a_id,
        owner_id=None,
        user_id="u",
        gateway=_SessionStopGateway(),
        executor=FakeExecutor(),
        active=False,
        deactivated_at=asyncio.get_running_loop().time(),
        resync_complete=True,
        reconciled=True,
    )
    sessions = {a_id: session}
    gateway = TradeGateway([], dry_run=True)

    async def no_configs() -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(gateway, "_active_configs", no_configs)
    try:
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())  # noqa: SLF001
        assert a_id in sessions  # drain 窗口内旧会话未断开
        parent = _CaptureBus()
        scoped = _ScopedBus(parent, a_id)  # type: ignore[arg-type]
        await scoped.publish(
            "trade.fill",
            {
                "order_id": f"drain-{a_id}",
                "instance_id": "manual",
                "contract": "rb2701",
                "symbol": "rb",
                "direction": "LONG",
                "offset": "OPEN",
                "quantity": "1",
                "filled_quantity": "1",
                "avg_fill_price": "3067",
                "price": "3067",
                "commission": "0",
                "trade_id": "drain-trade-1",
                "status": "FILLED",
                "ts": "14:05:30",
            },
        )
        payload = parent.published[0][1]
        assert payload["account_id"] == a_id
        assert await FillWriter().persist(payload) is True
    finally:
        gateway._quote_redis.close()  # noqa: SLF001
    async with db.session() as db_session:
        trades = (await db_session.execute(select(models.Trade))).scalars().all()
    assert len(trades) == 1
    assert trades[0].trade_id == "drain-trade-1"
    assert int(trades[0].account_id) == a_id


async def test_cancel_resync_tasks_clears_pending_and_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2：退出时统一取消 resync 任务并清空 pending/retries。"""
    gateway = TradeGateway([], dry_run=True)

    async def never(_session: GatewaySession) -> bool:
        await asyncio.sleep(3600)
        return True

    monkeypatch.setattr(gateway, "_resync_session", never)
    session = GatewaySession(
        account_id=7,
        owner_id=None,
        user_id="u",
        gateway=_SessionStopGateway(),
        executor=FakeExecutor(),
        resync_complete=False,
        active=True,
    )
    sessions = {7: session}
    try:
        gateway._schedule_resync(7, sessions, delay=0)  # noqa: SLF001
        gateway._resync_pending.add(7)  # noqa: SLF001
        gateway._resync_retries[7] = 3  # noqa: SLF001
        await asyncio.sleep(0)
        task = gateway._resync_tasks[7]  # noqa: SLF001
        await gateway._cancel_resync_tasks()  # noqa: SLF001
        assert task.cancelled()
        assert gateway._resync_tasks == {}  # noqa: SLF001
        assert gateway._resync_pending == set()  # noqa: SLF001
        assert gateway._resync_retries == {}  # noqa: SLF001
    finally:
        gateway._quote_redis.close()  # noqa: SLF001


# ---- P0-3：对账成交按柜台交易日（7x24 虚拟交易日） ----


async def test_local_snapshot_returns_trade_date_and_skips_natural_day_filter(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """传入柜台交易日时返回全部成交（带 trade_date），不再按自然日截断。"""
    monkeypatch.setattr(tg_module, "database", db)
    account_id = await _seed_resync_account(db)
    trade_date, ts = _old_trade_day()
    await _seed_trade_with_date(
        db, account_id, trade_date=trade_date, ts=ts, trade_id="TR-LOCAL-DATE"
    )
    _positions, _orders, legacy_trades, _skipped = await reconciliation_service_module.local_snapshot(
        account_id, database=db
    )
    assert legacy_trades == []  # 旧逻辑：两天前的成交不在“当前自然日”
    _positions, _orders, trades, _skipped = await reconciliation_service_module.local_snapshot(
        account_id, trade_date=trade_date, database=db
    )
    assert len(trades) == 1
    assert trades[0]["trade_date"] == trade_date
    assert Decimal(trades[0]["quantity"]) == Decimal("2")


async def test_reconcile_uses_broker_trade_date_not_natural_day(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W1-02/07/08 根因回归：柜台 TradeDate=两天前、本地 trade_date 一致 → 对账通过。"""
    monkeypatch.setattr(tg_module, "database", db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_resync_account(db)
    trade_date, ts = _old_trade_day()
    await _seed_trade_with_date(
        db, account_id, trade_date=trade_date, ts=ts, trade_id="TR-OLD-DAY"
    )
    snapshot = {
        "positions": [
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": "2",
                "TodayPosition": "0",
                "YdPosition": "2",
            }
        ],
        "orders": [],
        "trades": [
            {
                "OrderRef": "999",
                "InstrumentID": "rb2701",
                "TradeID": "TR-OLD-DAY",
                "Volume": "2",
                "Price": "3000",
                "Direction": "0",
                "OffsetFlag": "0",
                "TradeDate": trade_date,
                "TradeTime": "16:36:00",
            }
        ],
    }
    fake = _ResyncGateway(snapshot)
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=fake,
        executor=None,
        reconciled=True,
        epoch=fake.session_epoch,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._reconcile_session(session)  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    assert session.reconciled is True


async def test_reconcile_falls_back_when_broker_trade_date_missing(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """柜台 TradeDate 为空：回退旧的自然日过滤（并记录告警），不得崩溃。"""
    monkeypatch.setattr(tg_module, "database", db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_resync_account(db)
    trade_date, ts = _old_trade_day()
    await _seed_trade_with_date(
        db, account_id, trade_date=trade_date, ts=ts, trade_id="TR-NO-DATE"
    )
    snapshot = {
        "positions": [],
        "orders": [],
        "trades": [
            {
                "OrderRef": "999",
                "InstrumentID": "rb2701",
                "TradeID": "TR-NO-DATE",
                "Volume": "2",
                "Price": "3000",
                "Direction": "0",
                "OffsetFlag": "0",
                "TradeTime": "16:36:00",
            }
        ],
    }
    fake = _ResyncGateway(snapshot)
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=fake,
        executor=None,
        reconciled=True,
        epoch=fake.session_epoch,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._reconcile_session(session)  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    # 回退旧逻辑：本地自然日过滤后无成交，仍报告差异（fail-closed）
    assert session.reconciled is False


async def test_local_snapshot_skips_unidentifiable_legacy_trades(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """无 trade_date/trade_id 的历史成交无法对账定位，不得永久阻断当日对账。"""
    monkeypatch.setattr(tg_module, "database", db)
    account_id = await _seed_resync_account(db)
    trade_date, ts = _old_trade_day()
    await _seed_trade_with_date(
        db, account_id, trade_date=trade_date, ts=ts, trade_id="TR-IDENTIFIED"
    )
    await _seed_unidentified_trade(db, account_id, ts=ts)
    _positions, _orders, trades, skipped = await reconciliation_service_module.local_snapshot(
        account_id, trade_date=trade_date, database=db
    )
    assert [trade["trade_id"] for trade in trades] == ["TR-IDENTIFIED"]
    assert skipped == 1


# ---- 周期对账日志节流：60s 循环不重复刷屏，fail-closed 语义不变 ----

_RECONCILE_LOG_LOGGER = "trade_gateway"


def _reconcile_ok_snapshot(trade_date: str, *, quantity: str = "2") -> dict[str, Any]:
    """与 _seed_trade_with_date 本地投影一致的柜台快照（对账通过）。"""
    return {
        "positions": [
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": quantity,
                "TodayPosition": "0",
                "YdPosition": quantity,
            }
        ],
        "orders": [],
        "trades": [
            {
                "OrderRef": "999",
                "InstrumentID": "rb2701",
                "TradeID": "TR-LOG",
                "Volume": quantity,
                "Price": "3000",
                "Direction": "0",
                "OffsetFlag": "0",
                "TradeDate": trade_date,
                "TradeTime": "16:36:00",
            }
        ],
    }


async def _reconcile_logging_session(
    db: Database,
    monkeypatch: pytest.MonkeyPatch,
    snapshot: dict[str, Any],
) -> tuple[int, Any, GatewaySession, TradeGateway]:
    """建好账号/本地成交/对账会话与 gateway，供日志节流用例复用。"""
    monkeypatch.setattr(tg_module, "database", db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_resync_account(db)
    fake = _ResyncGateway(snapshot)
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=fake,
        executor=None,
        reconciled=False,
        epoch=fake.session_epoch,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    return account_id, fake, session, gateway


async def test_reconcile_success_log_once_per_trade_day(
    db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """同一交易日连续两次成功对账只输出一次汇总（60s 循环不刷屏）。"""
    trade_date, ts = _old_trade_day()
    account_id, _fake, session, gateway = await _reconcile_logging_session(
        db, monkeypatch, _reconcile_ok_snapshot(trade_date)
    )
    await _seed_trade_with_date(
        db, account_id, trade_date=trade_date, ts=ts, trade_id="TR-LOG"
    )
    try:
        with caplog.at_level("INFO", logger=_RECONCILE_LOG_LOGGER):
            await gateway._reconcile_session(session)  # noqa: SLF001
            await gateway._reconcile_session(session)  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    messages = [record.getMessage() for record in caplog.records]
    assert sum("CTP 对账通过" in message for message in messages) == 1
    assert session.reconciled is True


async def test_reconcile_success_log_repeats_after_trade_day_rolls(
    db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """跨交易日重置节流：新交易日再次成功会输出新的首轮汇总。"""
    trade_date, ts = _old_trade_day()
    snapshot = _reconcile_ok_snapshot(trade_date)
    account_id, fake, session, gateway = await _reconcile_logging_session(
        db, monkeypatch, snapshot
    )
    await _seed_trade_with_date(
        db, account_id, trade_date=trade_date, ts=ts, trade_id="TR-LOG"
    )
    next_day = (datetime.strptime(trade_date, "%Y%m%d") + timedelta(days=1)).strftime(
        "%Y%m%d"
    )
    next_snapshot = _reconcile_ok_snapshot(trade_date)
    next_snapshot["trading_day"] = next_day
    try:
        with caplog.at_level("INFO", logger=_RECONCILE_LOG_LOGGER):
            await gateway._reconcile_session(session)  # noqa: SLF001
            fake._snapshot = next_snapshot  # noqa: SLF001
            await gateway._reconcile_session(session)  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    messages = [record.getMessage() for record in caplog.records]
    assert sum("CTP 对账通过" in message for message in messages) == 2
    assert session.reconciled is True


async def test_reconcile_failure_log_once_until_diff_changes_then_recovery(
    db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """成功→失败→同差异持续失败→差异变化→恢复：失败按签名输出、恢复一次。"""
    trade_date, ts = _old_trade_day()
    ok_snapshot = _reconcile_ok_snapshot(trade_date)
    account_id, fake, session, gateway = await _reconcile_logging_session(
        db, monkeypatch, ok_snapshot
    )
    await _seed_trade_with_date(
        db, account_id, trade_date=trade_date, ts=ts, trade_id="TR-LOG"
    )
    failing = _reconcile_ok_snapshot(trade_date)
    failing["positions"][0]["Position"] = "1"
    try:
        with caplog.at_level("INFO", logger=_RECONCILE_LOG_LOGGER):
            await gateway._reconcile_session(session)  # noqa: SLF001
            fake._snapshot = failing  # noqa: SLF001
            await gateway._reconcile_session(session)  # noqa: SLF001
            await gateway._reconcile_session(session)  # noqa: SLF001 同差异
            changed = _reconcile_ok_snapshot(trade_date)
            changed["positions"][0]["Position"] = "0"
            fake._snapshot = changed  # noqa: SLF001
            await gateway._reconcile_session(session)  # noqa: SLF001 差异变化
            fake._snapshot = _reconcile_ok_snapshot(trade_date)  # noqa: SLF001
            await gateway._reconcile_session(session)  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    messages = [record.getMessage() for record in caplog.records]
    assert sum("CTP 对账未通过" in message for message in messages) == 2
    assert sum("CTP 对账恢复通过" in message for message in messages) == 1
    assert session.reconciled is True


async def test_reconcile_legacy_skip_log_once_per_trade_day(
    db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """同交易日 legacy 历史成交跳过提示只输出一次（未来同类数据不刷屏）。"""
    trade_date, ts = _old_trade_day()
    # 柜台持仓 3 手 = 可识别成交 2 手 + legacy 投影 1 手；成交快照只对齐
    # 可识别的那笔（legacy 按设计被排除，不参与成交对账）。
    snapshot = _reconcile_ok_snapshot(trade_date, quantity="3")
    snapshot["trades"][0]["Volume"] = "2"
    account_id, _fake, session, gateway = await _reconcile_logging_session(
        db, monkeypatch, snapshot
    )
    await _seed_trade_with_date(
        db, account_id, trade_date=trade_date, ts=ts, trade_id="TR-LOG"
    )
    await _seed_unidentified_trade(db, account_id, ts=ts)
    try:
        with caplog.at_level("INFO", logger=_RECONCILE_LOG_LOGGER):
            await gateway._reconcile_session(session)  # noqa: SLF001
            await gateway._reconcile_session(session)  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    messages = [record.getMessage() for record in caplog.records]
    assert sum("对账跳过" in message for message in messages) == 1


# ---- B7：周期对账把柜台撤单终态落 CANCELLED ----


async def test_reconcile_applies_broker_cancelled_snapshot_and_passes(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B7：本地活动 + 柜台 5/3 → 对账前落 CANCELLED，order_diffs 为空且不阻断。"""
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_resync_account(db)
    async with db.session() as session:
        order = models.Order(
            order_id="manual-stale",
            idempotency_key="ctp:manual-stale",
            account_id=account_id,
            instance_id="manual",
            contract="rb2701",
            symbol="rb",
            direction="LONG",
            offset="OPEN",
            quantity=Decimal("1"),
            price_type="LIMIT",
            limit_price=Decimal("2950"),
            status="SUBMITTED",
            filled_quantity=Decimal("0"),
            order_ref="799708664",
            front_id=1,
            session_id=907630615,
        )
        session.add(order)
    snapshot = {
        "positions": [],
        "orders": [
            {
                "OrderRef": "799708664",
                "InstrumentID": "rb2701",
                "OrderStatus": "5",
                "OrderSubmitStatus": "3",
                "StatusMsg": "",
                "VolumeTotalOriginal": "1",
                "VolumeTraded": "0",
                "Direction": "0",
                "CombOffsetFlag": "0",
                "LimitPrice": "2950",
                "FrontID": "1",
                "SessionID": "907630615",
            }
        ],
        "trades": [],
    }
    fake = _ResyncGateway(snapshot)
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=fake,
        executor=None,
        reconciled=False,
        epoch=fake.session_epoch,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._reconcile_session(session)  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    assert session.reconciled is True
    async with db.session() as db_session:
        row = (
            await db_session.execute(
                select(models.Order).where(models.Order.order_id == "manual-stale")
            )
        ).scalars().one()
        audits = (
            await db_session.execute(
                select(models.AuditLog).where(
                    models.AuditLog.action == "order.cancelled_from_broker_snapshot"
                )
            )
        ).scalars().all()
    assert row.status == "CANCELLED"
    assert len(audits) == 1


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
        monkeypatch.setattr(tg_module, "database", db)
        owner_id = await self._seed_user(db, username="disabled", status="disabled")
        await self._seed_instance(db, instance_id="i1", owner_id=owner_id)

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 1})])
        logger = __import__("logging").getLogger("test")
        await _consume_orders(
            executor, bus, logger, permission_check=tg_module._order_permission_denied
        )

        assert executor.calls == []  # 不下柜台
        channel, payload = bus.published[0]
        assert channel == "trade.order.status"
        assert payload["status"] == "ERROR"
        assert "权限已撤销" in str(payload["msg"])
        async with db.session() as session:
            risks = (
                await session.execute(
                    select(models.RiskEvent).where(
                        models.RiskEvent.rule == "PERMISSION_REVOKED"
                    )
                )
            ).scalars().all()
        assert len(risks) == 1
        assert risks[0].severity == "P0"
        assert risks[0].instance_id == "i1"

    async def test_active_sim_owner_is_allowed(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(tg_module, "database", db)
        owner_id = await self._seed_user(db, username="sim-owner", live_enabled=False)
        await self._seed_account(
            db, account_id=9301, owner_id=owner_id, environment="SIM"
        )
        await self._seed_instance(
            db,
            instance_id="i1",
            owner_id=owner_id,
            account_id=9301,
            environment="SIM",
        )

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 9301})])
        await _consume_orders(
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
        monkeypatch.setattr(tg_module, "database", db)
        owner_id = await self._seed_user(db, username="live-owner", live_enabled=False)
        await self._seed_account(
            db, account_id=9302, owner_id=owner_id, environment="LIVE"
        )
        await self._seed_instance(
            db,
            instance_id="i1",
            owner_id=owner_id,
            account_id=9302,
            environment="LIVE",
        )

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 9302})])
        await _consume_orders(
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
        monkeypatch.setattr(tg_module, "database", db)
        owner_id = await self._seed_user(db, username="no-account", live_enabled=True)
        await self._seed_account(db, account_id=9303, owner_id=owner_id, environment="SIM")
        await self._seed_instance(
            db, instance_id="i1", owner_id=owner_id, account_id=9303, environment="SIM"
        )
        # O4-D：无 account_id 的指令连 outbox 信封都无法通过（producer 不允许
        # 产生），因此直接验证权限层 INV-16-7 仍 fail-closed。
        denial = await tg_module._order_permission_denied(
            _payload_to_command({**PAYLOAD, "account_id": None})
        )
        assert denial is not None
        assert denial.reason_code == "PERMISSION_ACCOUNT_MISSING"
        assert "缺少交易账号" in denial.reason

    async def test_strategy_order_account_must_match_instance_binding(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A1-B16-10：订单账号 ≠ 实例绑定账号 → 拒绝、无占位、risk 事件。"""
        monkeypatch.setattr(tg_module, "database", db)
        owner_id = await self._seed_user(db, username="mismatch", live_enabled=True)
        await self._seed_account(db, account_id=9304, owner_id=owner_id, environment="SIM")
        await self._seed_account(db, account_id=9305, owner_id=owner_id, environment="SIM")
        await self._seed_instance(
            db, instance_id="i1", owner_id=owner_id, account_id=9304, environment="SIM"
        )
        executor = FakeExecutor()
        bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 9305})])
        await _consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )
        assert executor.calls == []
        assert "绑定账号不一致" in str(bus.published[0][1]["msg"])
        async with db.session() as session:
            risk = (
                await session.execute(
                    select(models.RiskEvent).where(
                        models.RiskEvent.rule == "PERMISSION_REVOKED"
                    )
                )
            ).scalars().one()
        assert risk.detail["reason_code"] == "PERMISSION_ACCOUNT_BINDING_MISMATCH"
        assert risk.detail["instance_bound_account_id"] == 9304
        assert risk.detail["account_id"] == 9305

    async def test_strategy_instance_without_binding_is_rejected(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(tg_module, "database", db)
        owner_id = await self._seed_user(db, username="unbound", live_enabled=True)
        await self._seed_instance(db, instance_id="i1", owner_id=owner_id)
        executor = FakeExecutor()
        bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 9306})])
        await _consume_orders(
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
        monkeypatch.setattr(tg_module, "database", db)
        owner_id = await self._seed_user(db, username="bind-owner", live_enabled=True)
        other_id = await self._seed_user(db, username="other-owner", live_enabled=True)
        await self._seed_account(db, account_id=9307, owner_id=other_id, environment="SIM")
        await self._seed_instance(
            db, instance_id="i1", owner_id=owner_id, account_id=9307, environment="SIM"
        )
        executor = FakeExecutor()
        bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 9307})])
        await _consume_orders(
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
        monkeypatch.setattr(tg_module, "database", db)
        owner_id = await self._seed_user(db, username="live-ok", live_enabled=True)
        await self._seed_account(db, account_id=9308, owner_id=owner_id, environment="LIVE")
        await self._seed_instance(
            db, instance_id="i1", owner_id=owner_id, account_id=9308, environment="LIVE"
        )
        executor = FakeExecutor()
        bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 9308})])
        await _consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )
        assert len(executor.calls) == 1

    async def test_manual_order_checks_account_owner(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(tg_module, "database", db)
        owner_id = await self._seed_user(db, username="manual-owner")
        await self._seed_account(db, account_id=901, owner_id=owner_id)
        manual_payload = {**PAYLOAD, "instance_id": "manual", "account_id": 901}

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", manual_payload)])
        await _consume_orders(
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
        await _consume_orders(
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
        monkeypatch.setattr(tg_module, "database", db)
        owner_id = await self._seed_user(db, username="sim-manual", live_enabled=False)
        await self._seed_account(
            db, account_id=911, owner_id=owner_id, environment="SIM"
        )
        manual_payload = {**PAYLOAD, "instance_id": "manual", "account_id": 911}

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", manual_payload)])
        await _consume_orders(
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
        monkeypatch.setattr(tg_module, "database", db)
        owner_id = await self._seed_user(db, username="live-manual", live_enabled=False)
        await self._seed_account(
            db, account_id=912, owner_id=owner_id, environment="LIVE"
        )
        manual_payload = {**PAYLOAD, "instance_id": "manual", "account_id": 912}

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", manual_payload)])
        await _consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )

        assert executor.calls == []
        assert "实盘权限已关闭" in str(bus.published[0][1]["msg"])
        async with db.session() as session:
            risk = (
                await session.execute(
                    select(models.RiskEvent).where(
                        models.RiskEvent.rule == "PERMISSION_REVOKED"
                    )
                )
            ).scalars().one()
            audit = (
                await session.execute(
                    select(models.AuditLog).where(
                        models.AuditLog.action == "trade.order.permission_revoked"
                    )
                )
            ).scalars().one()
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
        monkeypatch.setattr(tg_module, "database", db)
        owner_id = await self._seed_user(db, username="live-ok", live_enabled=True)
        await self._seed_account(
            db, account_id=913, owner_id=owner_id, environment="LIVE"
        )
        manual_payload = {**PAYLOAD, "instance_id": "manual", "account_id": 913}

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", manual_payload)])
        await _consume_orders(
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
        monkeypatch.setattr(tg_module, "database", db)
        owner_id = await self._seed_user(
            db, username=f"disabled-{environment}", status="disabled", live_enabled=True
        )
        await self._seed_account(
            db, account_id=914, owner_id=owner_id, environment=environment
        )
        manual_payload = {**PAYLOAD, "instance_id": "manual", "account_id": 914}

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", manual_payload)])
        await _consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )

        assert executor.calls == []
        assert "用户已被管理员禁用" in str(bus.published[0][1]["msg"])
        async with db.session() as session:
            risks = (
                await session.execute(
                    select(models.RiskEvent).where(
                        models.RiskEvent.rule == "PERMISSION_REVOKED"
                    )
                )
            ).scalars().all()
        assert len(risks) == 1
        assert risks[0].detail["reason_code"] == "PERMISSION_USER_DISABLED"

    async def test_manual_unknown_environment_without_live_enabled_is_rejected(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A1-87-16 / INV-87-11：UNKNOWN 按 LIVE 处理，缺授权即拒。"""
        monkeypatch.setattr(tg_module, "database", db)
        owner_id = await self._seed_user(db, username="unknown-manual", live_enabled=False)
        await self._seed_account(
            db, account_id=915, owner_id=owner_id, environment="UNKNOWN"
        )
        manual_payload = {**PAYLOAD, "instance_id": "manual", "account_id": 915}

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", manual_payload)])
        await _consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )

        assert executor.calls == []
        assert "账号环境未知" in str(bus.published[0][1]["msg"])
        async with db.session() as session:
            risk = (
                await session.execute(
                    select(models.RiskEvent).where(
                        models.RiskEvent.rule == "PERMISSION_REVOKED"
                    )
                )
            ).scalars().one()
        assert risk.detail["reason_code"] == "PERMISSION_ACCOUNT_ENV_UNKNOWN"
        assert risk.detail["owner_id"] == owner_id
        assert risk.detail["account_environment"] == "UNKNOWN"
        assert risk.detail["effective_environment"] == "LIVE"

    async def test_manual_unknown_environment_with_live_enabled_is_allowed(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A1-87-16：UNKNOWN 按 LIVE 处理，live_enabled=true 仍放行。"""
        monkeypatch.setattr(tg_module, "database", db)
        owner_id = await self._seed_user(db, username="unknown-ok", live_enabled=True)
        await self._seed_account(
            db, account_id=916, owner_id=owner_id, environment="UNKNOWN"
        )
        manual_payload = {**PAYLOAD, "instance_id": "manual", "account_id": 916}

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", manual_payload)])
        await _consume_orders(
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
        monkeypatch.setattr(tg_module, "database", db)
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
        await _consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )

        assert len(executor.calls) == 1
        async with db.session() as session:
            risks = (await session.execute(select(models.RiskEvent))).scalars().all()
        assert risks == []

    async def test_manual_missing_account_is_rejected(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A1-87-17：手动单账号不存在必须拒绝，不得放行。"""
        monkeypatch.setattr(tg_module, "database", db)
        await self._seed_user(db, username="missing-account", live_enabled=True)
        manual_payload = {**PAYLOAD, "instance_id": "manual", "account_id": 99999}

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", manual_payload)])
        await _consume_orders(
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
        monkeypatch.setattr(tg_module, "database", db)
        owner_id = await self._seed_user(db, username="live-denied", live_enabled=False)
        await self._seed_account(
            db, account_id=918, owner_id=owner_id, environment="LIVE"
        )
        manual_payload = {**PAYLOAD, "instance_id": "manual", "account_id": 918}
        reserved: list[OrderCommand] = []

        async def reserve(command: OrderCommand) -> bool:
            reserved.append(command)
            return True

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", manual_payload)])
        await _consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
            reserve=reserve,
        )

        assert reserved == []
        assert executor.calls == []

    async def test_owner_missing_is_rejected(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(tg_module, "database", db)
        await self._seed_instance(db, instance_id="i1", owner_id=None)

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 1})])
        await _consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )

        assert executor.calls == []
        assert "缺少有效归属用户" in str(bus.published[0][1]["msg"])

    async def test_permission_check_db_unavailable_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _BrokenDatabase:
            def session(self):  # noqa: ANN202
                raise RuntimeError("db down")

        monkeypatch.setattr(tg_module, "database", _BrokenDatabase())
        executor = FakeExecutor()
        bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 1})])
        await _consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )

        assert executor.calls == []
        # O4-D：权限校验 DB 不可用属基础设施暂态，保持 PUBLISHED 等重发，
        # 不写终态、不发执行回执（不再直发 ERROR）。
        assert bus.published == []


# ---------------------------------------------------------------- F80-B 行情选源
class _QuoteRedis:
    """trade_gateway 同步 Redis 替身：只实现 get，并记录读取 key。"""

    def __init__(self, values: dict[str, Any] | None = None) -> None:
        self.values = dict(values or {})
        self.reads: list[str] = []

    def get(self, key: str) -> str | None:
        self.reads.append(key)
        return self.values.get(key)


def _quote_gateway(
    values: dict[str, Any] | None, environments: dict[int, str]
) -> TradeGateway:
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments = dict(environments)  # noqa: SLF001
    gateway._quote_reader = QuoteSnapshotReader(  # noqa: SLF001
        prefix="autotrade", sync_client=_QuoteRedis(values)
    )
    return gateway


def _tq_quote(
    *, contract: str = "SHFE.rb2701", last: str = "3000", ts: str | None = None
) -> dict[str, Any]:
    return {
        "symbol": "rb",
        "contract": contract,
        "source": "tq",
        "ts": ts or datetime.now().isoformat(),
        "last": last,
        "pre_settlement": "2900",
        "volume": "10",
        "open_interest": "20",
        "bids": [["2999", "1"]],
        "asks": [["3001", "1"]],
    }


def _ctp_quote(
    *,
    account_id: int = 331,
    contract: str = "rb2701",
    last: str = "4000",
    ts: str | None = None,
) -> dict[str, Any]:
    return {
        "symbol": "rb",
        "contract": contract,
        "account_id": account_id,
        "source": "ctp",
        "ts": ts or datetime.now().isoformat(),
        "last": last,
        "pre_settlement": "3900",
        "volume": "10",
        "open_interest": "20",
        "bids": [["3999", "1"]],
        "asks": [["4001", "1"]],
    }


def _tq_key() -> str:
    return "autotrade:md:last:rb"


def _ctp_key(account_id: int = 331) -> str:
    return f"autotrade:md:ctp:last:{account_id}:rb2701"


def test_live_tick_and_payload_never_fall_back_to_tq() -> None:
    """F80-B2：LIVE 无 CTP 时执行 Tick/payload 均为 None，即使 TQ 快照有效。"""
    gateway = _quote_gateway({_tq_key(): json.dumps(_tq_quote())}, {331: "LIVE"})

    assert gateway._tick_from_snapshot("rb2701", 331) is None  # noqa: SLF001
    assert gateway._quote_payload("rb", "rb2701", 331) is None  # noqa: SLF001


def test_live_tick_uses_only_own_account_ctp_quote() -> None:
    """F80-B1：LIVE 执行 Tick 来自本账号 CTP 快照。"""
    gateway = _quote_gateway({_ctp_key(): json.dumps(_ctp_quote())}, {331: "LIVE"})

    tick = gateway._tick_from_snapshot("rb2701", 331)  # noqa: SLF001
    assert tick is not None
    assert tick.last_price == Decimal("4000")
    assert tick.symbol == "rb2701"
    payload = gateway._quote_payload("rb", "rb2701", 331)  # noqa: SLF001
    assert payload is not None
    assert payload["source"] == "ctp"


def test_sim_tick_reads_tq_snapshot() -> None:
    """F80-B3：SIM 执行 Tick 读 TQ 品种快照。"""
    gateway = _quote_gateway({_tq_key(): json.dumps(_tq_quote())}, {331: "SIM"})

    tick = gateway._tick_from_snapshot("rb2701", 331)  # noqa: SLF001
    assert tick is not None
    assert tick.last_price == Decimal("3000")


def test_ctp_quote_is_account_isolated() -> None:
    """INV-80-2：A 账号快照不能被 B 账号读取，payload 账号不符也拒绝。"""
    gateway = _quote_gateway(
        {
            _ctp_key(332): json.dumps(_ctp_quote(account_id=332)),
            _ctp_key(331): json.dumps(_ctp_quote(account_id=332)),
        },
        {331: "LIVE", 332: "LIVE"},
    )

    assert gateway._tick_from_snapshot("rb2701", 331) is None  # noqa: SLF001
    tick = gateway._tick_from_snapshot("rb2701", 332)  # noqa: SLF001
    assert tick is not None
    assert tick.last_price == Decimal("4000")


def test_protective_tick_never_falls_back_to_tq_in_live() -> None:
    """F80-B8 前置：LIVE 保护单无 CTP 时不读 TQ，返回 None 等待延后。"""
    gateway = _quote_gateway({_tq_key(): json.dumps(_tq_quote())}, {331: "LIVE"})
    row = SimpleNamespace(
        contract="rb2701",
        account_id=331,
        protective_id="po-f80b",
        instance_id=None,
    )

    assert gateway._protective_tick(row) is None  # noqa: SLF001


async def test_order_margin_check_binds_quote_to_command_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F80-B9 前置：R-10 的行情读取必须带委托账号，且沿用 reader 不回退 TQ。"""

    class _SessionCtx:
        async def __aenter__(self) -> object:
            return object()

        async def __aexit__(self, *_exc: object) -> bool:
            return False

    class _Database:
        def session(self) -> _SessionCtx:
            return _SessionCtx()

    calls: list[int | None] = []

    async def _fake_evaluate(
        _command: OrderCommand,
        _session: object,
        *,
        quote_payload: Any,
        main_contract: Any,
    ) -> None:
        del main_contract
        quote_payload("rb", "rb2701")
        return None

    monkeypatch.setattr(tg_module, "database", _Database())
    monkeypatch.setattr(tg_module, "evaluate_open_margin", _fake_evaluate)

    def _quote(
        _symbol: str, _contract: str, account_id: int | None = None
    ) -> dict[str, Any]:
        calls.append(account_id)
        return _ctp_quote()

    command = _payload_to_command({**PAYLOAD, "offset": "OPEN", "account_id": 331})
    denial = await tg_module._order_margin_check(
        command,
        quote_payload=_quote,
        main_contract=lambda _symbol: "rb2701",
    )

    assert denial is None
    assert calls == [331]


def test_r10_quote_missing_raises_for_live_without_ctp() -> None:
    """F80-B9：LIVE 无 CTP 时 R-10 拿到 None 必须拒绝，而不是按 TQ 价放行。"""
    gateway = _quote_gateway({_tq_key(): json.dumps(_tq_quote())}, {331: "LIVE"})

    with pytest.raises(margin_risk_module.RiskDataUnavailable, match="行情快照缺失"):
        margin_risk_module._quote_last(  # noqa: SLF001
            gateway._quote_payload("rb", "rb2701", 331),  # noqa: SLF001
            symbol="rb",
            contract="rb2701",
            main_contract=lambda _symbol: "rb2701",
            now=datetime.now(),
        )


# ---------------------------------------------------------------- F80 执行行情门
def _quote_snapshot(
    *,
    quality: QuoteQuality,
    reason: QuoteUnavailableReason | None = None,
    environment: str = "LIVE",
) -> QuoteSnapshot:
    available = quality not in (QuoteQuality.UNAVAILABLE,)
    return QuoteSnapshot(
        account_id=331,
        environment=environment,
        symbol="rb",
        contract="rb2701",
        ts=datetime.now() if available else None,
        last=Decimal("4000") if available else None,
        pre_settlement=Decimal("3900") if available else None,
        source="ctp" if environment == "LIVE" else "tq",
        quality=quality,
        reason=reason,
    )


class TestExecutionQuoteGate:
    """F80 §10.1：所有 OPEN（含手工单）必须先拿本账号执行源快照。"""

    async def test_live_open_with_executable_quote_passes(self) -> None:
        command = _payload_to_command(
            {**PAYLOAD, "offset": "OPEN", "account_id": 331}
        )
        calls: list[tuple[str, str | None, int | None]] = []

        def _read(symbol: str, contract: str | None, account_id: int | None) -> QuoteSnapshot:
            calls.append((symbol, contract, account_id))
            return _quote_snapshot(quality=QuoteQuality.EXECUTABLE)

        denial = await tg_module._order_quote_check(  # noqa: SLF001
            command,
            read_quote=_read,
            environment_for=lambda _account_id: "LIVE",
        )

        assert denial is None
        assert calls == [("rb", "rb2701", 331)]

    async def test_live_open_without_ctp_quote_is_rejected(self) -> None:
        """F80-B2：LIVE 无 CTP → QUOTE_UNAVAILABLE，附 reason/account/capability。"""
        command = _payload_to_command(
            {**PAYLOAD, "offset": "OPEN", "account_id": 331}
        )
        denial = await tg_module._order_quote_check(  # noqa: SLF001
            command,
            read_quote=lambda *_args: _quote_snapshot(
                quality=QuoteQuality.UNAVAILABLE,
                reason=QuoteUnavailableReason.CTP_NO_TICK,
            ),
            environment_for=lambda _account_id: "LIVE",
        )

        assert denial is not None
        assert denial.reason_code == "QUOTE_UNAVAILABLE"
        assert denial.detail["reason"] == "CTP_NO_TICK"
        assert denial.detail["environment"] == "LIVE"
        assert denial.detail["account_id"] == 331
        assert denial.detail["expected_quality"] == "executable"

    async def test_closed_quote_never_passes_execution_gate(self) -> None:
        """收盘快照 available 但非 executable：LIVE 开仓必须被拒。"""
        command = _payload_to_command(
            {**PAYLOAD, "offset": "OPEN", "account_id": 331}
        )
        denial = await tg_module._order_quote_check(  # noqa: SLF001
            command,
            read_quote=lambda *_args: _quote_snapshot(quality=QuoteQuality.CLOSED),
            environment_for=lambda _account_id: "LIVE",
        )

        assert denial is not None
        assert denial.reason_code == "QUOTE_UNAVAILABLE"
        assert denial.detail["quality"] == "closed"
        assert denial.detail["expected_quality"] == "executable"

    async def test_manual_open_order_is_gated_too(self) -> None:
        """手工单不经过 R-10，但同样不得绕过 LIVE 执行行情门。"""
        command = _payload_to_command(
            {
                **PAYLOAD,
                "instance_id": "manual",
                "offset": "OPEN",
                "account_id": 331,
            }
        )
        calls: list[str] = []

        def _read(symbol: str, *_args: object) -> QuoteSnapshot:
            calls.append(symbol)
            return _quote_snapshot(
                quality=QuoteQuality.UNAVAILABLE,
                reason=QuoteUnavailableReason.CTP_SESSION_UNAVAILABLE,
            )

        denial = await tg_module._order_quote_check(  # noqa: SLF001
            command,
            read_quote=_read,
            environment_for=lambda _account_id: "LIVE",
        )

        assert calls == ["rb"]
        assert denial is not None
        assert denial.detail["reason"] == "CTP_SESSION_UNAVAILABLE"

    async def test_close_order_does_not_require_quote(self) -> None:
        """平仓/撤单不依赖行情，行情门不得阻断降风险动作。"""
        command = _payload_to_command({**PAYLOAD, "offset": "CLOSE_TODAY"})
        calls: list[str] = []

        def _read(symbol: str, *_args: object) -> QuoteSnapshot:
            calls.append(symbol)
            return _quote_snapshot(quality=QuoteQuality.UNAVAILABLE)

        denial = await tg_module._order_quote_check(  # noqa: SLF001
            command,
            read_quote=_read,
            environment_for=lambda _account_id: "LIVE",
        )

        assert denial is None
        assert calls == []

    async def test_sim_requires_sim_executable_and_ensures_symbol(self) -> None:
        """SIM 只认 sim_executable；执行前先按需订阅并等待 TQ。"""
        command = _payload_to_command(
            {**PAYLOAD, "offset": "OPEN", "account_id": 331}
        )
        ensured: list[tuple[str, int | None]] = []

        async def _ensure(symbol: str, account_id: int | None) -> None:
            ensured.append((symbol, account_id))

        denial = await tg_module._order_quote_check(  # noqa: SLF001
            command,
            read_quote=lambda *_args: _quote_snapshot(
                quality=QuoteQuality.SIM_EXECUTABLE, environment="SIM"
            ),
            environment_for=lambda _account_id: "SIM",
            ensure_symbol=_ensure,
        )

        assert denial is None
        assert ensured == [("rb", 331)]

        wrong = await tg_module._order_quote_check(  # noqa: SLF001
            command,
            read_quote=lambda *_args: _quote_snapshot(
                quality=QuoteQuality.EXECUTABLE, environment="SIM"
            ),
            environment_for=lambda _account_id: "SIM",
        )
        assert wrong is not None
        assert wrong.detail["expected_quality"] == "sim_executable"

    async def test_quote_read_exception_is_fail_closed(self) -> None:
        command = _payload_to_command(
            {**PAYLOAD, "offset": "OPEN", "account_id": 331}
        )

        def _read(*_args: object) -> QuoteSnapshot:
            raise RuntimeError("redis down")

        denial = await tg_module._order_quote_check(  # noqa: SLF001
            command,
            read_quote=_read,
            environment_for=lambda _account_id: "LIVE",
        )

        assert denial is not None
        assert denial.detail["reason"] == "REDIS_UNAVAILABLE"


class TestExecutionQuoteGateConsume:
    """出口消费链路：行情门拒绝不下柜台，写 risk_events/audit 并回 ERROR。"""

    async def test_live_open_quote_unavailable_writes_risk_event(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(tg_module, "database", db)
        payload = {
            **PAYLOAD,
            "instance_id": "manual",
            "offset": "OPEN",
            "account_id": 331,
        }

        async def _quote_check(_command: OrderCommand) -> Any:
            return tg_module.ExecutionQuoteDenial(
                "QUOTE_UNAVAILABLE",
                "执行行情不可用（CTP_NO_TICK）",
                {
                    "reason": "CTP_NO_TICK",
                    "environment": "LIVE",
                    "account_id": 331,
                    "contract": "rb2701",
                    "symbol": "rb",
                    "capability": None,
                },
            )

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", payload)])
        logger = __import__("logging").getLogger("test")

        await _consume_orders(executor, bus, logger, quote_check=_quote_check)

        assert executor.calls == []
        channel, published = bus.published[0]
        assert channel == "trade.order.status"
        assert published["status"] == "ERROR"
        assert published["error_code"] == "QUOTE_UNAVAILABLE"
        assert published["risk_rule"] == "QUOTE_UNAVAILABLE"
        assert published["account_id"] == 331

        async with db.session() as session:
            risks = (
                await session.execute(
                    select(models.RiskEvent).where(
                        models.RiskEvent.rule == "QUOTE_UNAVAILABLE"
                    )
                )
            ).scalars().all()
            audits = (
                await session.execute(
                    select(models.AuditLog).where(
                        models.AuditLog.action == "trade.order.quote_rejected"
                    )
                )
            ).scalars().all()
        assert len(risks) == 1
        assert risks[0].severity == "P1"
        assert risks[0].detail["reason"] == "CTP_NO_TICK"
        assert risks[0].detail["account_id"] == 331
        assert len(audits) == 1


# ---------------------------------------------------------------- RC-D 缓存资金新鲜度
def test_broker_snapshot_fresh_rejects_stale_or_invalid() -> None:
    """P1：Redis 资金快照超过 180s/缺失/非法/未来时间均视为不可用。"""
    now = datetime(2026, 11, 21, 10, 0, tzinfo=UTC)
    assert tg_module._broker_snapshot_fresh(  # noqa: SLF001
        (now - timedelta(seconds=179)).isoformat(), now=now
    )
    assert not tg_module._broker_snapshot_fresh(  # noqa: SLF001
        (now - timedelta(seconds=181)).isoformat(), now=now
    )
    assert not tg_module._broker_snapshot_fresh(None, now=now)  # noqa: SLF001
    assert not tg_module._broker_snapshot_fresh("not-a-time", now=now)  # noqa: SLF001
    assert not tg_module._broker_snapshot_fresh(  # noqa: SLF001
        (now + timedelta(seconds=1)).isoformat(), now=now
    )


async def test_cached_broker_account_skips_stale_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1：陈旧快照不返回资金摘要，偏差预检随之跳过（不做 100% 噪音告警）。"""
    payloads = {
        "fresh": json.dumps(
            {
                "checked_at": datetime.now(UTC).isoformat(),
                "account": {"Balance": "1000000", "CurrMargin": "1"},
            }
        ),
        "stale": json.dumps(
            {
                "checked_at": (
                    datetime.now(UTC) - timedelta(minutes=10)
                ).isoformat(),
                "account": {"Balance": "1000000", "CurrMargin": "1"},
            }
        ),
    }
    current = {"key": "fresh"}

    class _FakeRedis:
        async def get(self, _key: str) -> str | None:
            return payloads[current["key"]]

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(
        tg_module.redis_async, "from_url", lambda *_a, **_k: _FakeRedis()
    )
    gateway = object.__new__(tg_module.TradeGateway)
    fresh = await gateway._cached_broker_account(7)  # noqa: SLF001
    assert fresh["Balance"] == "1000000"
    current["key"] = "stale"
    assert await gateway._cached_broker_account(7) == {}  # noqa: SLF001


# ---- F-10-P1-C：柜台持仓归零统一 sweep（成交后快照 + 周期对账） ----


async def _seed_sweep_account(db: Database) -> int:
    async with db.session() as session:
        user = models.WebUser(
            username=f"sweep-{uuid4().hex[:8]}", password_hash="x", role="user"
        )
        session.add(user)
        await session.flush()
        account = models.TradeAccount(
            owner_id=user.id,
            name=f"sweep-acct-{uuid4().hex[:6]}",
            broker_id="9999",
            user_id=f"sweep-{uuid4().hex[:6]}",
            encrypted_password="x",
            md_front="tcp://md",
            trade_front="tcp://td",
        )
        session.add(account)
        await session.flush()
        return int(account.id)


async def _seed_sweep_protective(
    db: Database,
    account_id: int,
    *,
    contract: str = "rb2701",
    direction: str = "LONG",
    instance_id: str | None = None,
    status: str = "ARMED",
    created_at: datetime | None = None,
    updated_at: datetime | None = None,
    quantity: str = "2",
    oco_group: str | None = None,
    kind: str = "STOP_LOSS",
) -> str:
    async with db.session() as session:
        account = await session.get(models.TradeAccount, account_id)
        assert account is not None
        protective_id = f"sweep-{uuid4().hex[:10]}"
        old = datetime.now(UTC) - timedelta(
            seconds=po_service.PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS + 60
        )
        created = created_at or old
        session.add(
            models.ProtectiveOrder(
                protective_id=protective_id,
                owner_id=account.owner_id,
                account_id=account_id,
                instance_id=instance_id,
                contract=contract,
                symbol="".join(ch for ch in contract if not ch.isdigit()),
                position_direction=direction,
                kind=kind,
                trigger_price=Decimal("3000" if kind == "STOP_LOSS" else "3200"),
                trigger_when="LTE" if kind == "STOP_LOSS" else "GTE",
                quantity=Decimal(quantity),
                trailing_mode="NONE",
                oco_group=oco_group or f"oco-{protective_id}",
                status=status,
                created_by="manual",
                # 默认早于 flat sweep/数量收敛新单宽限；宽限用例显式传刚创建/更新时间。
                created_at=created,
                updated_at=updated_at or created,
            )
        )
        await session.flush()
        return protective_id


async def _protective_status(db: Database, protective_id: str) -> str:
    async with db.session() as session:
        row = (
            await session.execute(
                select(models.ProtectiveOrder).where(
                    models.ProtectiveOrder.protective_id == protective_id
                )
            )
        ).scalar_one()
        return str(row.status)


async def _protective_quantity(db: Database, protective_id: str) -> Decimal:
    async with db.session() as session:
        row = (
            await session.execute(
                select(models.ProtectiveOrder).where(
                    models.ProtectiveOrder.protective_id == protective_id
                )
            )
        ).scalar_one()
        return Decimal(row.quantity)


async def _sweep_audits(db: Database) -> list[dict[str, Any]]:
    async with db.session() as session:
        rows = (
            await session.execute(
                select(models.AuditLog)
                .where(models.AuditLog.action == po_service.AUDIT_PROTECTIVE_AUTO_CANCEL)
                .order_by(models.AuditLog.id)
            )
        ).scalars()
        return [dict(row.detail) for row in rows]


async def _quantity_sync_audits(db: Database) -> list[dict[str, Any]]:
    async with db.session() as session:
        rows = (
            await session.execute(
                select(models.AuditLog)
                .where(
                    models.AuditLog.action
                    == po_service.AUDIT_PROTECTIVE_QUANTITY_SYNC
                )
                .order_by(models.AuditLog.id)
            )
        ).scalars()
        return [dict(row.detail) for row in rows]


class _SweepGateway:
    """持仓/对账快照替身（不连 CTP）；可注入查询异常。"""

    ready = True
    session_epoch = 1

    def __init__(
        self,
        *,
        positions: list[dict[str, Any]] | None = None,
        positions_error: Exception | None = None,
        positions_invalid: bool = False,
        snapshot: dict[str, Any] | Exception | None = None,
    ) -> None:
        self._positions = positions or []
        self._positions_error = positions_error
        self._positions_invalid = positions_invalid
        self._snapshot = snapshot

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    def position_snapshot(self) -> Any:
        if self._positions_error is not None:
            raise self._positions_error
        if self._positions_invalid:
            return None
        return list(self._positions)

    def account_snapshot(self) -> dict[str, Any]:
        return {"Available": "100000"}

    async def reconciliation_snapshot(self) -> dict[str, Any]:
        if isinstance(self._snapshot, Exception):
            raise self._snapshot
        return self._snapshot or {"positions": [], "orders": [], "trades": []}

    def restore_orders(self, _rows: list[dict[str, Any]]) -> None:
        return None


def _sweep_session(
    account_id: int, gateway: _SweepGateway, *, resync_complete: bool = True
) -> GatewaySession:
    return GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="sweep",
        gateway=gateway,
        executor=None,
        reconciled=True,
        epoch=gateway.session_epoch,
        resync_complete=resync_complete,
        active=True,
    )


async def test_fill_snapshot_flat_cancels_armed_protectives(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """成交后快照 rows 为空 → 同账号 ARMED 取消，审计 source=FILL_SNAPSHOT。"""
    monkeypatch.setattr(tg_module, "database", db)

    async def noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", noop)
    account_id = await _seed_sweep_account(db)
    protective_id = await _seed_sweep_protective(db, account_id)
    gateway = TradeGateway([], dry_run=True)
    fake = _SweepGateway(positions=[])
    try:
        await gateway._refresh_position_snapshot(  # noqa: SLF001
            account_id, {account_id: _sweep_session(account_id, fake)}
        )
    finally:
        gateway._quote_redis.close()

    assert await _protective_status(db, protective_id) == "CANCELLED"
    audits = await _sweep_audits(db)
    assert [item["protective_id"] for item in audits] == [protective_id]
    assert audits[0]["source"] == po_service.AUTO_CANCEL_SOURCE_FILL_SNAPSHOT
    assert audits[0]["reason"] == po_service.AUTO_CANCEL_REASON_BROKER_FLAT_CONFIRMED


async def test_fill_snapshot_keeps_armed_when_scope_still_held(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tg_module, "database", db)

    async def noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", noop)
    account_id = await _seed_sweep_account(db)
    protective_id = await _seed_sweep_protective(
        db, account_id, instance_id="inst-live"
    )
    fake = _SweepGateway(
        positions=[
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": "2",
                "TodayPosition": "0",
                "YdPosition": "2",
            }
        ]
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._refresh_position_snapshot(  # noqa: SLF001
            account_id, {account_id: _sweep_session(account_id, fake)}
        )
    finally:
        gateway._quote_redis.close()

    assert await _protective_status(db, protective_id) == "ARMED"
    assert await _sweep_audits(db) == []


async def test_fill_snapshot_query_failure_does_not_cancel(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """查询失败绝不按 flat 处理：保护单保持 ARMED，不写 sweep 审计。"""
    monkeypatch.setattr(tg_module, "database", db)
    account_id = await _seed_sweep_account(db)
    protective_id = await _seed_sweep_protective(db, account_id)
    fake = _SweepGateway(positions_error=RuntimeError("query timeout"))
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._refresh_position_snapshot(  # noqa: SLF001
            account_id, {account_id: _sweep_session(account_id, fake)}
        )
    finally:
        gateway._quote_redis.close()

    assert await _protective_status(db, protective_id) == "ARMED"
    assert await _sweep_audits(db) == []


async def test_fill_snapshot_partial_close_shrinks_manual_protective(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """部分平仓后成功快照 → 同 scope 手工保护单按剩余持仓缩量。"""
    monkeypatch.setattr(tg_module, "database", db)

    async def noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", noop)
    account_id = await _seed_sweep_account(db)
    pid = await _seed_sweep_protective(db, account_id, quantity="2")
    fake = _SweepGateway(
        positions=[
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": "1",
                "TodayPosition": "0",
                "YdPosition": "1",
            }
        ]
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._refresh_position_snapshot(  # noqa: SLF001
            account_id, {account_id: _sweep_session(account_id, fake)}
        )
    finally:
        gateway._quote_redis.close()

    assert await _protective_status(db, pid) == "ARMED"
    assert await _protective_quantity(db, pid) == Decimal("1")
    audits = await _quantity_sync_audits(db)
    assert [item["protective_id"] for item in audits] == [pid]
    assert audits[0]["before_quantity"] == "2"
    assert audits[0]["after_quantity"] == "1"
    assert audits[0]["source"] == po_service.AUTO_CANCEL_SOURCE_FILL_SNAPSHOT
    assert await _sweep_audits(db) == []


async def test_fill_snapshot_partial_close_keeps_other_contract_and_direction(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """scope 精确：只缩同账号同合约同方向，异合约/反方向不动。"""
    monkeypatch.setattr(tg_module, "database", db)

    async def noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", noop)
    account_id = await _seed_sweep_account(db)
    target = await _seed_sweep_protective(db, account_id, quantity="2")
    other_contract = await _seed_sweep_protective(
        db, account_id, contract="rb2705", quantity="2"
    )
    other_direction = await _seed_sweep_protective(
        db, account_id, direction="SHORT", quantity="2"
    )
    fake = _SweepGateway(
        positions=[
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": "1",
                "TodayPosition": "0",
                "YdPosition": "1",
            },
            {
                "InstrumentID": "rb2705",
                "PosiDirection": "2",
                "Position": "2",
                "TodayPosition": "0",
                "YdPosition": "2",
            },
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "3",
                "Position": "2",
                "TodayPosition": "0",
                "YdPosition": "2",
            },
        ]
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._refresh_position_snapshot(  # noqa: SLF001
            account_id, {account_id: _sweep_session(account_id, fake)}
        )
    finally:
        gateway._quote_redis.close()

    assert await _protective_quantity(db, target) == Decimal("1")
    assert await _protective_quantity(db, other_contract) == Decimal("2")
    assert await _protective_quantity(db, other_direction) == Decimal("2")


async def test_fill_snapshot_partial_close_strategy_uses_instance_quantity(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """策略单按实例持仓缩量：账号持仓 5、实例 1 → 保护单缩到 1 而非 5。"""
    monkeypatch.setattr(tg_module, "database", db)

    async def noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", noop)
    account_id = await _seed_sweep_account(db)
    await _seed_instance_fill(
        db, instance_id="inst-sync", account_id=account_id, quantity="1"
    )
    pid = await _seed_sweep_protective(
        db, account_id, instance_id="inst-sync", quantity="2"
    )
    fake = _SweepGateway(
        positions=[
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": "5",
                "TodayPosition": "0",
                "YdPosition": "5",
            }
        ]
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._refresh_position_snapshot(  # noqa: SLF001
            account_id, {account_id: _sweep_session(account_id, fake)}
        )
    finally:
        gateway._quote_redis.close()

    assert await _protective_quantity(db, pid) == Decimal("1")


async def test_fill_snapshot_strategy_partial_close_shrinks_strategy_protective(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B020-11：策略部分平仓成交后快照回调 → 实例持仓减、策略保护单缩。

    实例持仓来自 trades 投影（与 live runtime 的 ownership 同源），
    本路径不改 ownership 表；这里断言成交投影减量后保护单按实例口径缩量。
    """
    monkeypatch.setattr(tg_module, "database", db)

    async def noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", noop)
    account_id = await _seed_sweep_account(db)
    await _seed_instance_fill(
        db, instance_id="inst-partial", account_id=account_id, quantity="2"
    )
    await _seed_instance_close_fill(
        db, instance_id="inst-partial", account_id=account_id, quantity="1"
    )
    pid = await _seed_sweep_protective(
        db, account_id, instance_id="inst-partial", quantity="2"
    )
    fake = _SweepGateway(
        positions=[
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": "5",
                "TodayPosition": "0",
                "YdPosition": "5",
            }
        ]
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._refresh_position_snapshot(  # noqa: SLF001
            account_id, {account_id: _sweep_session(account_id, fake)}
        )
    finally:
        gateway._quote_redis.close()

    assert await _protective_quantity(db, pid) == Decimal("1")
    audits = await _quantity_sync_audits(db)
    assert [item["protective_id"] for item in audits] == [pid]
    assert audits[0]["before_quantity"] == "2"
    assert audits[0]["after_quantity"] == "1"


async def test_fill_snapshot_partial_close_defers_strategy_without_resync(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """会话未 resync：实例持仓不可信，策略单保持原量（fail-closed）。"""
    monkeypatch.setattr(tg_module, "database", db)

    async def noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", noop)
    account_id = await _seed_sweep_account(db)
    await _seed_instance_fill(
        db, instance_id="inst-pending", account_id=account_id, quantity="1"
    )
    pid = await _seed_sweep_protective(
        db, account_id, instance_id="inst-pending", quantity="2"
    )
    fake = _SweepGateway(
        positions=[
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": "5",
                "TodayPosition": "0",
                "YdPosition": "5",
            }
        ]
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._refresh_position_snapshot(  # noqa: SLF001
            account_id,
            {
                account_id: _sweep_session(
                    account_id, fake, resync_complete=False
                )
            },
        )
    finally:
        gateway._quote_redis.close()

    assert await _protective_quantity(db, pid) == Decimal("2")
    assert await _quantity_sync_audits(db) == []


async def test_protective_trigger_then_snapshot_syncs_other_armed(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """保护单触发成交后快照：同 scope 其它 ARMED 单收敛到剩余持仓。"""
    monkeypatch.setattr(tg_module, "database", db)

    async def noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", noop)
    account_id = await _seed_sweep_account(db)
    fired = await _seed_sweep_protective(
        db, account_id, quantity="2", status="FILLED"
    )
    other = await _seed_sweep_protective(db, account_id, quantity="2")
    fake = _SweepGateway(
        positions=[
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": "1",
                "TodayPosition": "0",
                "YdPosition": "1",
            }
        ]
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._refresh_position_snapshot(  # noqa: SLF001
            account_id, {account_id: _sweep_session(account_id, fake)}
        )
    finally:
        gateway._quote_redis.close()

    assert await _protective_quantity(db, fired) == Decimal("2")
    assert await _protective_quantity(db, other) == Decimal("1")


async def test_fill_snapshot_failure_does_not_shrink_quantities(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """快照查询失败：不缩量、不写数量审计（保留旧数量等下一轮）。"""
    monkeypatch.setattr(tg_module, "database", db)
    account_id = await _seed_sweep_account(db)
    pid = await _seed_sweep_protective(db, account_id, quantity="2")
    fake = _SweepGateway(positions_error=RuntimeError("query timeout"))
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._refresh_position_snapshot(  # noqa: SLF001
            account_id, {account_id: _sweep_session(account_id, fake)}
        )
    finally:
        gateway._quote_redis.close()

    assert await _protective_quantity(db, pid) == Decimal("2")
    assert await _quantity_sync_audits(db) == []


async def test_reconcile_snapshot_flat_cancels_armed_protectives(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """60s 周期对账成功拿到 flat 快照 → 同 scope ARMED 取消，审计来源对账。"""
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_sweep_account(db)
    protective_id = await _seed_sweep_protective(db, account_id)
    fake = _SweepGateway(snapshot={"positions": [], "orders": [], "trades": []})
    session = _sweep_session(account_id, fake)
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._reconcile_session(session)  # noqa: SLF001
    finally:
        gateway._quote_redis.close()

    assert session.reconciled is True
    assert await _protective_status(db, protective_id) == "CANCELLED"
    audits = await _sweep_audits(db)
    assert [item["protective_id"] for item in audits] == [protective_id]
    assert audits[0]["source"] == po_service.AUTO_CANCEL_SOURCE_RECONCILE_SNAPSHOT


async def test_reconcile_snapshot_failure_does_not_cancel(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_sweep_account(db)
    protective_id = await _seed_sweep_protective(db, account_id)
    fake = _SweepGateway(snapshot=RuntimeError("session not ready"))
    session = _sweep_session(account_id, fake)
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._reconcile_session(session)  # noqa: SLF001
    finally:
        gateway._quote_redis.close()

    assert session.reconciled is False
    assert await _protective_status(db, protective_id) == "ARMED"
    assert await _sweep_audits(db) == []


async def test_fill_snapshot_flat_keeps_newly_created_protective_within_grace(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧 flat 快照与刚创建保护单并发：宽限内保持，等下一轮快照再判断。"""
    monkeypatch.setattr(tg_module, "database", db)

    async def noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", noop)
    account_id = await _seed_sweep_account(db)
    protective_id = await _seed_sweep_protective(
        db, account_id, created_at=datetime.now(UTC)
    )
    fake = _SweepGateway(positions=[])
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._refresh_position_snapshot(  # noqa: SLF001
            account_id, {account_id: _sweep_session(account_id, fake)}
        )
    finally:
        gateway._quote_redis.close()

    assert await _protective_status(db, protective_id) == "ARMED"
    assert await _sweep_audits(db) == []


async def test_fill_snapshot_none_rows_is_failure_not_flat(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """position_snapshot 返回 None 不是空持仓：按失败处理，不 sweep、不撤单。"""
    monkeypatch.setattr(tg_module, "database", db)
    account_id = await _seed_sweep_account(db)
    protective_id = await _seed_sweep_protective(db, account_id)
    fake = _SweepGateway(positions_invalid=True)
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._refresh_position_snapshot(  # noqa: SLF001
            account_id, {account_id: _sweep_session(account_id, fake)}
        )
    finally:
        gateway._quote_redis.close()

    assert await _protective_status(db, protective_id) == "ARMED"
    assert await _sweep_audits(db) == []
    async with db.session() as session:
        rules = (
            await session.execute(
                select(models.RiskEvent.rule).where(
                    models.RiskEvent.rule == tg_module.MANUAL_CLOSE_SNAPSHOT_STALE
                )
            )
        ).scalars().all()
    assert rules == [tg_module.MANUAL_CLOSE_SNAPSHOT_STALE]


# ---- F-10-P1-C：触发前确认无持仓 → ARMED 直接 CANCELLED（非 REJECTED） ----


async def _trigger_without_position_gateway(
    monkeypatch: pytest.MonkeyPatch,
    *,
    account_id: int,
    owner_id: int,
    gateway: Any,
    executor: Any,
) -> TradeGateway:
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=gateway,
        executor=executor,
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    gateway_obj = TradeGateway([], dry_run=True)
    gateway_obj._account_environments[account_id] = "SIM"  # noqa: SLF001
    monkeypatch.setattr(
        gateway_obj,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=datetime.now(UTC),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        await gateway_obj._check_protectives({account_id: session})  # noqa: SLF001
        await gateway_obj._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway_obj._quote_redis.close()
    return gateway_obj


async def _protective_result_audits(db: Database) -> list[dict[str, Any]]:
    async with db.session() as session:
        rows = (
            await session.execute(
                select(models.AuditLog)
                .where(models.AuditLog.action == "protective.result")
                .order_by(models.AuditLog.id)
            )
        ).scalars()
        return [dict(row.detail) for row in rows]


async def test_protective_trigger_without_position_cancels_instead_of_rejected(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """手动保护单触价但柜台已 flat：ARMED→CANCELLED，不执行、不写 error。"""
    monkeypatch.setattr(po_service, "database", db)
    monkeypatch.setattr(tg_module, "database", db)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    executor = FakeExecutor(db=db)
    gateway_session = _ProtectiveGateway(total="0", today="0")

    await _trigger_without_position_gateway(
        monkeypatch,
        account_id=account_id,
        owner_id=owner_id,
        gateway=gateway_session,
        executor=executor,
    )

    assert executor.calls == []
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
    assert row.status == "CANCELLED"
    assert row.error is None
    audits = await _protective_result_audits(db)
    assert audits == [
        {
            "protective_id": "po-w1-09",
            "account_id": account_id,
            "contract": "rb2701",
            "position_direction": "LONG",
            "instance_id": None,
            "symbol": "rb",
            "oco_group": None,
            "kind": "STOP_LOSS",
            "quantity": "2",
            "roll_plan_id": None,
            "before_status": "ARMED",
            "after_status": "CANCELLED",
            "reason": po_service.PROTECTIVE_CANCEL_NO_POSITION_REASON,
        }
    ]


async def test_protective_trigger_without_position_only_cancels_current_row(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """策略 instance 持仓为 0：只取消当前行，同账号其它 ARMED 行保持不动。"""
    monkeypatch.setattr(po_service, "database", db)
    monkeypatch.setattr(tg_module, "database", db)
    owner_id, account_id = await _seed_protective(
        db, instance_id="inst-flat", protective_id="po-flat"
    )
    async with db.session() as session:
        session.add(
            models.ProtectiveOrder(
                protective_id="po-keep",
                owner_id=owner_id,
                account_id=account_id,
                contract="rb2705",
                symbol="rb",
                position_direction="LONG",
                kind="STOP_LOSS",
                trigger_price=Decimal("2000"),
                trigger_when="LTE",
                quantity=Decimal("2"),
                status="ARMED",
                created_by="manual",
            )
        )
    executor = FakeExecutor(db=db)

    await _trigger_without_position_gateway(
        monkeypatch,
        account_id=account_id,
        owner_id=owner_id,
        gateway=_ProtectiveGateway(total="0", today="0"),
        executor=executor,
    )

    assert executor.calls == []
    async with db.session() as db_session:
        rows = {
            row.protective_id: row
            for row in (
                await db_session.execute(select(models.ProtectiveOrder))
            ).scalars()
        }
    assert rows["po-flat"].status == "CANCELLED"
    assert rows["po-flat"].error is None
    assert rows["po-keep"].status == "ARMED"
    audits = await _protective_result_audits(db)
    assert [item["protective_id"] for item in audits] == ["po-flat"]
    assert audits[0]["instance_id"] == "inst-flat"
    assert audits[0]["after_status"] == "CANCELLED"
