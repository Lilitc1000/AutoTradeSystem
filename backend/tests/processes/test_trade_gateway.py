"""M3-e2 测试：指令解析 + 订阅执行链路 + dry-run（Fake 总线，不连 CTP）。"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any

import pytest

from futures_trading.processes.trade_gateway import (
    INACTIVE_DRAIN_SECONDS,
    GatewaySession,
    TradeGateway,
    _AccountRouter,
    _consume_orders,
    _payload_to_command,
    _ScopedBus,
)
from futures_trading.trading.application.dtos import OrderCommand
from futures_trading.trading.domain.model.order import Direction, Offset, PriceType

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


class FakeBus:
    """最小总线替身：可注入订阅消息 + 收集发布。"""

    def __init__(self, messages: list[tuple[str, dict[str, Any]]] | None = None) -> None:
        self._messages = messages or []
        self.published: list[tuple[str, dict[str, Any]]] = []

    async def subscribe(self, *channels: str):  # noqa: ARG002 - 对齐真 bus 签名
        for channel, payload in self._messages:
            yield channel, payload
        # 让 gather 能正常退出（不再有新消息）
        await asyncio.sleep(0)

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        self.published.append((channel, payload))


class FakeExecutor:
    def __init__(self, *, completed: bool = True, raise_error: bool = False) -> None:
        self._completed = completed
        self._raise = raise_error
        self.calls: list[OrderCommand] = []

    async def execute(self, command: OrderCommand) -> Any:
        self.calls.append(command)
        if self._raise:
            raise RuntimeError("boom")
        from futures_trading.trading.application.execution import ExecutionResult

        return ExecutionResult(
            requested=command.quantity,
            filled=command.quantity if self._completed else 1,
            remaining=(0 if self._completed else command.quantity - 1),
            attempts=1,
            avg_price=Decimal("3067"),
            completed=self._completed,
        )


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


async def test_consume_orders_publishes_status() -> None:
    executor = FakeExecutor()
    bus = FakeBus([("trade.order", PAYLOAD)])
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
    bus = FakeBus([("trade.order", PAYLOAD)])
    await _consume_orders(executor, bus, __import__("logging").getLogger("test"))
    assert bus.published[0][1]["status"] == "PARTIAL"
    assert bus.published[0][1]["remaining"] == "2"


async def test_execution_error_publishes_error_status() -> None:
    executor = FakeExecutor(raise_error=True)
    bus = FakeBus([("trade.order", PAYLOAD)])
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


class _RouterSession:
    def __init__(self, account_id: int, *, reconciled: bool = True) -> None:
        self.account_id = account_id
        self.reconciled = reconciled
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

    async def prepare(symbol: str) -> None:
        prepared.append(symbol)

    router = _AccountRouter(sessions, prepare)
    command = _payload_to_command({**PAYLOAD, "account_id": 8})
    await router.execute(command)
    assert sessions[7].executed == []
    assert sessions[8].executed[0].account_id == 8
    assert prepared == ["rb"]


async def test_account_router_rejects_missing_or_unreconciled() -> None:
    sessions = {7: _RouterSession(7, reconciled=False)}
    router = _AccountRouter(sessions, lambda _s: asyncio.sleep(0))
    with pytest.raises(RuntimeError, match="缺少 account_id"):
        await router.execute(_payload_to_command(PAYLOAD))
    with pytest.raises(RuntimeError, match="对账未通过"):
        await router.execute(_payload_to_command({**PAYLOAD, "account_id": 7}))


async def test_account_router_rejects_draining_account() -> None:
    session = _RouterSession(7)
    session.active = False
    router = _AccountRouter({7: session}, lambda _s: asyncio.sleep(0))
    with pytest.raises(RuntimeError, match="已停用"):
        await router.execute(_payload_to_command({**PAYLOAD, "account_id": 7}))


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
    assert "account_id" not in parent.published[1][1]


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
