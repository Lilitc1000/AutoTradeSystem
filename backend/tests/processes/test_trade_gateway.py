"""trade_gateway 基础用例：指令协议、outbox 消费、幂等占位、账号路由与会话停止。

由 ``test_trade_gateway.py`` 按场景拆出；仅移动定义与 import，
测试函数体/断言/parametrize/fixture 语义不变。
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any, cast

import pytest
from sqlalchemy import func, select

from futures_trading.common.order_contract import Direction, Offset, PriceType
from futures_trading.common.order_dto import OrderCommand
from futures_trading.common.types import Price, Quantity
from futures_trading.processes import trade_gateway as tg_module
from futures_trading.processes.trade_gateway import (
    GatewaySession,
    TradeGateway,
    _AccountRouter,
    _ensure_not_locked,
    _reject_order,
    _reserve_order,
)
from futures_trading.processes.trade_gateway_support import _ScopedBus
from futures_trading.trading.application.execution import lock_guard
from futures_trading.trading.application.execution import order_projection as order_projection_module
from futures_trading.trading.application.execution import outbox_consume_status as outbox_consume_status_module
from futures_trading.trading.application.execution import reconciliation_service as reconciliation_service_module
from futures_trading.trading.application.execution.lock_guard import LockedPositionError
from futures_trading.trading.application.execution.order_outbox_consumer import consume_orders
from futures_trading.trading.application.execution.order_projection import RESERVATION_REASON
from futures_trading.trading.application.execution.reconciliation import compare_orders
from futures_trading.trading.infrastructure.messaging.bus_order_port import command_to_payload
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database

from ._outbox_gateway_support import patch_gateway_db, payload_to_command, publish_status
from ._trade_gateway_core_support import PAYLOAD, FakeBus, FakeExecutor, _CaptureBus, _RouterSession
from ._trade_gateway_core_support import _stub_outbox_store as _stub_outbox_store


def test_payload_to_command_roundtrip() -> None:
    command = payload_to_command(PAYLOAD)
    assert command.contract == "rb2701"
    assert command.symbol == "rb"
    assert command.direction is Direction.SHORT
    assert command.offset is Offset.CLOSE_TODAY
    assert command.quantity == 3
    assert command.price_type is PriceType.LIMIT
    assert command.limit_price == Decimal("3067")
    assert command.signal_id == "s-1"


def test_payload_defaults_and_symbol_fallback() -> None:
    command = payload_to_command({"contract": "rb2701", "quantity": 1})
    assert command.symbol == "rb"  # 未给 symbol 时从合约推导
    assert command.direction is Direction.LONG
    assert command.offset is Offset.OPEN
    assert command.price_type is PriceType.LIMIT
    assert command.limit_price is None


def test_payload_idempotency_key_mismatch_is_rejected() -> None:
    """F-82：发送端与接收端计算的幂等键不一致 = 协议错误，fail-closed 丢弃。"""
    with pytest.raises(ValueError, match="idempotency_key"):
        payload_to_command({**PAYLOAD, "idempotency_key": "forged-key"})


def test_payload_accepts_matching_idempotency_key() -> None:
    command = payload_to_command(PAYLOAD)
    restored = payload_to_command({**PAYLOAD, "idempotency_key": command.idempotency_key})
    assert restored.idempotency_key == command.idempotency_key


def test_command_payload_roundtrip_preserves_protective_fields() -> None:
    """止损/止盈/移动止损字段必须经真实总线协议往返不丢失。"""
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
    restored = payload_to_command(command_to_payload(command))
    assert restored.stop_loss_price == Decimal("2950")
    assert restored.take_profit_price == Decimal("3150")
    assert restored.trailing_mode == "TICKS"
    assert restored.trail_distance == Decimal("5")


async def test_consume_orders_publishes_status() -> None:
    executor = FakeExecutor()
    bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 1})])
    logger = __import__("logging").getLogger("test")
    await consume_orders(executor, bus, logger)
    assert len(executor.calls) == 1
    assert executor.calls[0].contract == "rb2701"
    channel, payload = bus.published[0]
    assert channel == "trade.order.status"
    assert payload["status"] == "FILLED"
    assert payload["filled"] == "3"


async def test_partial_fill_status() -> None:
    executor = FakeExecutor(completed=False)
    bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 1})])
    await consume_orders(executor, bus, __import__("logging").getLogger("test"))
    assert bus.published[0][1]["status"] == "PARTIAL"
    assert bus.published[0][1]["remaining"] == "2"


async def test_execution_error_publishes_error_status() -> None:
    executor = FakeExecutor(raise_error=True)
    bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 1})])
    await consume_orders(executor, bus, __import__("logging").getLogger("test"))
    assert bus.published[0][1]["status"] == "ERROR"
    assert "boom" in str(bus.published[0][1]["msg"])


async def test_bad_payload_is_dropped() -> None:
    """非法方向：解析失败应丢弃并继续（不拖垮出口）。"""
    executor = FakeExecutor()
    bad = {**PAYLOAD, "direction": "SIDEWAYS"}
    bus = FakeBus([("trade.order", bad)])
    await consume_orders(executor, bus, __import__("logging").getLogger("test"))
    assert executor.calls == []  # 未被下发
    assert bus.published == []


async def test_dry_run_does_not_execute() -> None:
    """dry-run：只解析并打印，不调用执行器（不占 CTP 连接）。"""
    bus = FakeBus([("trade.order", PAYLOAD)])
    await consume_orders(None, bus, __import__("logging").getLogger("test"), dry_run=True)
    assert bus.published == []


async def test_idempotent_duplicate_order_is_suppressed_without_submit(db, monkeypatch: pytest.MonkeyPatch) -> None:
    """F-82 A1-82-05：同 key 第二笔不下柜台 + 风险事件/审计。"""
    monkeypatch.setattr(order_projection_module, "database", db)
    await _seed_trade_account(db)
    executor = FakeExecutor()
    payload = {**PAYLOAD, "account_id": 1}
    bus = FakeBus([("trade.order", payload), ("trade.order", payload)])
    logger = __import__("logging").getLogger("test")

    await consume_orders(executor, bus, logger, reserve=_reserve_order)

    assert len(executor.calls) == 1  # 第二笔被占位抑制，不重复下发
    # 首笔正常执行回执；第二笔占位孤儿/已下发不得再产生执行回执。
    filled = [
        item for channel, item in bus.published if channel == "trade.order.status" and item.get("status") == "FILLED"
    ]
    assert len(filled) == 1

    async with db.session() as session:
        order_count = (await session.execute(select(func.count()).select_from(models.Order))).scalar_one()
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
                .where(models.AuditLog.action == order_projection_module.DUPLICATE_ORDER_AUDIT_ACTION)
            )
        ).scalar_one()
        assert audit_count == 1


async def test_idempotency_store_unavailable_rejects_order() -> None:
    """F-82：DB 不可用时拒绝报单（fail-closed），不得先下柜台再补记。"""
    executor = FakeExecutor()

    async def failing_reserve(command: OrderCommand) -> bool:  # noqa: ARG001 - failing_reserve 替换执行器回调需对齐真实签名
        raise RuntimeError("db down")

    bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 1})])
    await consume_orders(executor, bus, __import__("logging").getLogger("test"), reserve=failing_reserve)

    assert executor.calls == []
    # 占位存储不可用属基础设施暂态，保持 PUBLISHED 等 dispatcher 重发，
    # 不写终态、不发执行回执（由 outbox 状态与重试收敛）。
    assert bus.published == []


async def _seed_trade_account(db: Any, *, account_id: int = 1, owner_id: int = 1) -> None:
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


async def test_idempotency_reservation_rejected_when_executor_raises(db, monkeypatch: pytest.MonkeyPatch) -> None:
    """F-82 严重级：未下发柜台即失败 → 占位行 REJECTED，对账不再被阻断。"""
    monkeypatch.setattr(order_projection_module, "database", db)
    monkeypatch.setattr(outbox_consume_status_module, "database", db)  # 重复投递查订单状态
    await _seed_trade_account(db)
    executor = FakeExecutor(raise_error=True)
    payload = {**PAYLOAD, "account_id": 1}
    bus = FakeBus([("trade.order", payload), ("trade.order", payload)])

    await consume_orders(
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
    assert str(row.reject_reason).startswith(order_projection_module.RESERVATION_REJECTED_PREFIX)
    # 对账不得因占位行缺 OrderRef 而永久失败
    assert compare_orders(await _local_order_dicts(db), []) == ()
    # 第二笔重复投递由 outbox 抑制（订单已终态），不得再次执行。
    # 回执会同时写全局与账号频道；按 outbox_id 去重，只断言“一次重复抑制”。
    acked = {
        item.get("outbox_id") for _channel, item in bus.published if item.get("result_code") == "DUPLICATE_SUPPRESSED"
    }
    assert len(acked) == 1


async def test_idempotency_reservation_rejected_on_router_refusal(db, monkeypatch: pytest.MonkeyPatch) -> None:
    """F-82 严重级：Router 前置拒绝（未连接/对账失败/账号停用）同样置终态。"""
    monkeypatch.setattr(order_projection_module, "database", db)
    await _seed_trade_account(db)

    async def no_prepare(_symbol: str, _account_id: int | None = None) -> None:
        return None

    router = _AccountRouter({}, no_prepare)
    bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 1})])

    await consume_orders(
        router,
        bus,
        __import__("logging").getLogger("test"),
        reserve=_reserve_order,
        reject=_reject_order,
    )

    async with db.session() as session:
        row = (await session.execute(select(models.Order))).scalars().one()
    assert row.status == "REJECTED"
    assert str(row.reject_reason).startswith(order_projection_module.RESERVATION_REJECTED_PREFIX)
    assert compare_orders(await _local_order_dicts(db), []) == ()


class _SubmittedErrorExecutor(FakeExecutor):
    """模拟“已交给 OrderPort、执行期异常”：不得把占位行误置为废单。"""

    def has_submitted(self, _idempotency_key: str) -> bool:
        return True


async def test_submitted_order_exception_keeps_pending_and_reconcile_ok(db, monkeypatch: pytest.MonkeyPatch) -> None:
    """F-82：已提交柜台的异常保留 PENDING；对账按占位标记跳过、不阻断账号。"""
    monkeypatch.setattr(order_projection_module, "database", db)
    await _seed_trade_account(db)
    executor = _SubmittedErrorExecutor(raise_error=True)
    bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 1})])

    await consume_orders(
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


async def test_account_router_routes_by_account_id() -> None:
    sessions = {7: _RouterSession(7), 8: _RouterSession(8)}
    prepared: list[str] = []

    async def prepare(symbol: str, _account_id: int | None = None) -> None:
        prepared.append(symbol)

    router = _AccountRouter(sessions, prepare)
    command = payload_to_command({**PAYLOAD, "account_id": 8})
    await router.execute(command)
    assert sessions[7].executed == []
    assert sessions[8].executed[0].account_id == 8
    assert prepared == ["rb"]


async def test_account_router_rejects_missing_or_unreconciled() -> None:
    sessions = {7: _RouterSession(7, reconciled=False)}
    router = _AccountRouter(sessions, lambda _s, _a=None: asyncio.sleep(0))
    with pytest.raises(RuntimeError, match="缺少 account_id"):
        await router.execute(payload_to_command(PAYLOAD))
    # F-09=B：对账未通过只阻断新开仓（只减仓动作放行，见后续用例）。
    with pytest.raises(RuntimeError, match="对账未通过"):
        await router.execute(payload_to_command({**PAYLOAD, "account_id": 7, "offset": "OPEN"}))


async def test_account_router_isolates_reconciled_state() -> None:
    """A 对账失败只拒绝 A，B 仍可按自身状态报单。"""
    sessions = {7: _RouterSession(7, reconciled=False), 8: _RouterSession(8, reconciled=True)}
    router = _AccountRouter(sessions, lambda _s, _a=None: asyncio.sleep(0))
    open_payload = {**PAYLOAD, "offset": "OPEN"}
    with pytest.raises(RuntimeError, match="交易账号 7 对账未通过"):
        await router.execute(payload_to_command({**open_payload, "account_id": 7}))
    await router.execute(payload_to_command({**open_payload, "account_id": 8}))
    assert sessions[7].executed == []
    assert len(sessions[8].executed) == 1


async def test_account_router_allows_reduce_only_when_unreconciled() -> None:
    """F-09=B：reconciled=False 但 resync 完成时，平仓类只减仓指令放行。"""
    session = _RouterSession(7, reconciled=False)
    router = _AccountRouter({7: session}, lambda _s, _a=None: asyncio.sleep(0))
    with pytest.raises(RuntimeError, match="对账未通过"):
        await router.execute(payload_to_command({**PAYLOAD, "account_id": 7, "offset": "OPEN"}))
    for offset in ("CLOSE", "CLOSE_TODAY", "CLOSE_YESTERDAY"):
        await router.execute(payload_to_command({**PAYLOAD, "account_id": 7, "offset": offset}))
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
        await router.execute(payload_to_command({**PAYLOAD, "account_id": 7, "offset": "CLOSE"}))
    assert session.executed == []


async def test_account_router_rejects_draining_account() -> None:
    session = _RouterSession(7)
    session.active = False
    router = _AccountRouter({7: session}, lambda _s, _a=None: asyncio.sleep(0))
    with pytest.raises(RuntimeError, match="已停用"):
        await router.execute(payload_to_command({**PAYLOAD, "account_id": 7}))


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
            order_pk=order.id,
            quantity=Decimal("2"),
            price=Decimal("3000"),
            ts=datetime.now(UTC),
        )
        session.add(fill)
        return int(account.id)


async def test_local_snapshot_returns_order_triplet_fields(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """_local_snapshot 必须带出 order_ref/front_id/session_id。"""
    patch_gateway_db(monkeypatch, db)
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


async def test_refresh_session_orders_restores_from_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """重启后从 PG 恢复活动订单三件套（撤单不依赖纯内存）。"""
    patch_gateway_db(monkeypatch, db)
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
        await gateway._refresh_session_orders(session)
        restored = session.gateway.restored
        assert len(restored) == 1
        assert restored[0]["order_ref"] == "555"
        assert (restored[0]["front_id"], restored[0]["session_id"]) == (9, 10)
    finally:
        gateway._quote_redis.close()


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
    open_short = payload_to_command({**PAYLOAD, "account_id": account_id, "direction": "SHORT", "offset": "OPEN"})
    with pytest.raises(LockedPositionError, match="锁仓"):
        await router.execute(open_short)
    assert session.executed == []

    close_short = payload_to_command({**PAYLOAD, "account_id": account_id, "direction": "SHORT", "offset": "CLOSE"})
    await router.execute(close_short)
    assert session.executed[0].offset is Offset.CLOSE


async def test_scoped_bus_keeps_delayed_fill_account_id() -> None:
    """旧账号停用后到达的 trade.fill 必须保留原 account_id。"""
    parent = _CaptureBus()
    scoped = _ScopedBus(cast(tg_module.MessageBus, parent), 7)
    await scoped.publish("trade.fill", {"order_id": "old-order"})
    await scoped.publish("trade.order.status", {"status": "FILLED"})
    assert parent.published[0][1]["account_id"] == 7
    assert "account_id" not in parent.published[2][1]


async def test_scoped_bus_dual_writes_account_scoped_fill() -> None:
    """F-11：trade.fill 全局频道保留给内部消费者，同时双写账号作用域频道。"""
    parent = _CaptureBus()
    scoped = _ScopedBus(cast(tg_module.MessageBus, parent), 7)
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
    await publish_status(bus, {"order_id": "o-1", "account_id": 7, "status": "FILLED"})
    assert [channel for channel, _ in bus.published] == [
        "trade.order.status",
        "trade.order.status.acct.7",
    ]
    assert bus.published[0][1] == bus.published[1][1]

    bus_without_account = FakeBus()
    await publish_status(bus_without_account, {"order_id": "o-2", "status": "ERROR"})
    assert [channel for channel, _ in bus_without_account.published] == ["trade.order.status"]
