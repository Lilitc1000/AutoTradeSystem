"""trade_gateway 测试共享替身与种子助手（从冻结测试文件拆出）。

由 ``test_trade_gateway.py`` 按场景拆出；仅移动定义与 import，
测试函数体/断言/parametrize/fixture 语义不变。
"""

from __future__ import annotations

import asyncio
import queue
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from futures_trading.common.market_data_dto import Tick
from futures_trading.common.order_dto import OrderCommand
from futures_trading.common.security import hash_password
from futures_trading.trading.application.execution import ExecutionResult
from futures_trading.trading.infrastructure.ctp import adapters as adapters_module
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database

from ._outbox_gateway_support import stub_outbox_store, with_key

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
    """总线上只投递 outbox 信封；行内容与 payload 同源。"""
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
    """把 payload 包成 outbox 信封，并登记 fake 行（供 get_outbox）。"""
    outbox_id = str(payload.get("outbox_id") or f"ob-{uuid4().hex}")
    enriched = {**with_key(payload), "outbox_id": outbox_id}
    _OUTBOX_ROWS[outbox_id] = _outbox_row(enriched, outbox_id)
    return enriched


class FakeBus:
    """最小总线替身：可注入订阅消息 + 收集发布。
    硬切后 ``trade.order`` 必须是 outbox 信封：本替身为缺少
    ``outbox_id`` 的旧 payload 自动补一个并登记 fake 行，供 ``get_outbox``
    返回；不改变任何执行/门控逻辑。
    """

    def __init__(self, messages: list[tuple[str, dict[str, Any]]] | None = None) -> None:
        self._messages = []
        for channel, payload in messages or []:
            if channel == "trade.order":
                outbox_id = str(payload.get("outbox_id") or f"ob-{uuid4().hex}")
                payload = {**with_key(payload), "outbox_id": outbox_id}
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

    stub_outbox_store(monkeypatch, _get, _noop)


async def _persist_simulated_protective_fill(
    db: Database, command: OrderCommand, quantity: Decimal | str, *, seq: int
) -> str | None:
    """模拟 FillWriter 把保护单成交落库（权威成交投影）。"""
    lots = Decimal(str(quantity))
    if lots <= 0 or not command.signal_id or not str(command.signal_id).startswith("protective-"):
        return None
    suffix = uuid4().hex[:8]
    order_id = f"sim-{command.signal_id}-{seq}-{suffix}"
    async with db.session() as session:
        order = models.Order(
            order_id=order_id,
            idempotency_key=order_id,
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
    return order_id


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
        self,
        command: OrderCommand,
        tick: Tick | None = None,
    ) -> Any:
        del tick
        self.calls.append(command)
        if self._raise:
            raise RuntimeError("boom")

        result = ExecutionResult(
            requested=command.quantity,
            filled=command.quantity if self._completed else 1,
            remaining=(0 if self._completed else command.quantity - 1),
            attempts=1,
            avg_price=Decimal("3067"),
            completed=self._completed,
        )
        order_id: str | None = None
        if self._db is not None and result.filled > 0:
            self._seq += 1
            order_id = await _persist_simulated_protective_fill(self._db, command, result.filled, seq=self._seq)
        if order_id is not None:
            result = replace(result, order_ids=(order_id,), filled_order_ids=(order_id,))
        return result


def _offline_gateway(bus: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """不连 CTP 的真实 CtpTradeGateway（submit/_on_trade 走真实适配器逻辑）。"""

    class _AliveWorker:
        exitcode = 0

        def is_alive(self) -> bool:
            return True

    monkeypatch.setattr(adapters_module, "_load_ctp", lambda: (None, None))
    gateway = adapters_module.CtpTradeGateway(adapters_module.CtpConfig(), bus)
    gateway._worker = _AliveWorker()
    gateway._cmd_queue = queue.Queue()
    gateway._ready.set()
    gateway._front_id = 1
    gateway._session_id = 2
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
            environment="SIM",  # 测试用仿真账号：LIVE/UNKNOWN 未审批会按契约阻断开仓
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
        return int(account.id), models.WebUser(id=user.id, username=user.username, password_hash="x", role="user")


class _RouterSession:
    def __init__(self, account_id: int, *, reconciled: bool = True, resync_complete: bool = True) -> None:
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

                return ExecutionResult(
                    requested=command.quantity,
                    filled=command.quantity,
                    remaining=Decimal("0"),
                    attempts=1,
                    avg_price=Decimal("1"),
                    completed=True,
                )

        self.executor = _Exec(self)


class _CaptureBus:
    def __init__(self) -> None:
        self.published: list[tuple[str, dict[str, Any]]] = []

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        self.published.append((channel, payload))


class _StopGateway:
    def __init__(self) -> None:
        self.stopped = False

    async def stop(self) -> None:
        self.stopped = True
