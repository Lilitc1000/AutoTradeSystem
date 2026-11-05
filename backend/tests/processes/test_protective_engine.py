"""M4-G 保护单触发引擎：价格触发、OCO、账户路由。"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from futures_trading.common.security import hash_password
from futures_trading.common.types import Price, Quantity
from futures_trading.processes import trade_gateway as tg_module
from futures_trading.processes.trade_gateway import GatewaySession, TradeGateway
from futures_trading.trading.application import protective_order_service as po_service
from futures_trading.trading.application.dtos import OrderCommand, Tick
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    Order,
    ProtectiveOrder,
    Trade,
    TradeAccount,
    WebUser,
)

pytestmark = pytest.mark.asyncio


class _Gateway:
    def position_snapshot(self) -> list[dict[str, str]]:
        return [
            {
                "InstrumentID": "rb2701",
                "Position": "1",
                "TodayPosition": "1",
                "YdPosition": "0",
            }
        ]


class _Executor:
    def __init__(self, db: Database | None = None) -> None:
        self.commands: list[OrderCommand] = []
        self._db = db
        self._seq = 0

    async def execute(
        self, command: OrderCommand, tick: Tick | None = None  # noqa: ARG002 - 协议签名
    ) -> Any:
        from futures_trading.trading.application.execution import ExecutionResult

        self.commands.append(command)
        result = ExecutionResult(
            requested=command.quantity,
            filled=command.quantity,
            remaining=Quantity(Decimal("0")),
            attempts=1,
            avg_price=Price(Decimal("2990")),
            completed=True,
        )
        if self._db is not None and command.signal_id:
            self._seq += 1
            async with self._db.session() as db_session:
                order = Order(
                    order_id=f"sim-{command.signal_id}-{self._seq}",
                    idempotency_key=f"sim-{command.signal_id}-{self._seq}",
                    account_id=command.account_id,
                    instance_id=command.instance_id,
                    signal_id=command.signal_id,
                    contract=command.contract,
                    symbol=command.symbol,
                    direction=str(command.direction),
                    offset=str(command.offset),
                    quantity=Decimal(str(command.quantity)),
                    price_type=str(command.price_type),
                    limit_price=Decimal("2990"),
                    status="FILLED",
                    filled_quantity=Decimal(str(command.quantity)),
                    avg_fill_price=Decimal("2990"),
                )
                db_session.add(order)
                await db_session.flush()
                db_session.add(
                    Trade(
                        order_pk=order.id,
                        quantity=Decimal(str(command.quantity)),
                        price=Decimal("2990"),
                        trade_id=f"SIM-{command.signal_id}-{self._seq}",
                        ts=datetime.now(UTC),
                    )
                )
        return result


async def _seed(db: Database) -> tuple[int, int]:
    async with db.session() as session:
        user = WebUser(username="engine-owner", password_hash=hash_password("password8"), role="user")
        session.add(user)
        await session.flush()
        account = TradeAccount(
            owner_id=user.id,
            name="engine",
            broker_id="9999",
            user_id="engine",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://a",
            trade_front="tcp://a",
        )
        session.add(account)
        await session.flush()
        stop = ProtectiveOrder(
            protective_id="po-engine-stop", owner_id=user.id, account_id=account.id,
            contract="rb2701", symbol="rb", position_direction="LONG", kind="STOP_LOSS",
            trigger_price=Decimal("3000"), trigger_when="LTE", quantity=Decimal("1"),
            oco_group="oco-engine", status="ARMED",
        )
        take = ProtectiveOrder(
            protective_id="po-engine-take", owner_id=user.id, account_id=account.id,
            contract="rb2701", symbol="rb", position_direction="LONG", kind="TAKE_PROFIT",
            trigger_price=Decimal("3200"), trigger_when="GTE", quantity=Decimal("1"),
            oco_group="oco-engine", status="ARMED",
        )
        session.add_all([stop, take])
        return user.id, account.id


async def test_stop_triggers_close_and_cancels_oco(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(po_service, "database", db)
    monkeypatch.setattr(tg_module, "database", db)
    owner_id, account_id = await _seed(db)
    executor = _Executor(db)
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="engine",
        gateway=_Gateway(),
        executor=executor,
        reconciled=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    monkeypatch.setattr(
        gateway,
        "_tick_from_snapshot",
        lambda _contract: Tick(
            symbol="rb",
            ts=datetime.now(UTC),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        await gateway._check_protectives({account_id: session})
    finally:
        gateway._quote_redis.close()
    assert len(executor.commands) == 1
    command = executor.commands[0]
    assert command.account_id == account_id
    assert command.direction.value == "SHORT"
    assert command.offset.value == "CLOSE_TODAY"
    async with db.session() as db_session:
        rows = (await db_session.execute(select(ProtectiveOrder))).scalars().all()
    statuses = {row.kind: row.status for row in rows}
    assert statuses == {"STOP_LOSS": "FILLED", "TAKE_PROFIT": "CANCELLED"}
