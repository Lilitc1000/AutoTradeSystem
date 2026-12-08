"""O4-A：撤单 outbox 应用服务（真实 PG）。

覆盖设计页 §23.2/§23.3 / INV-O4A-2/3：
- CANCEL 行业务列从目标订单复制（quantity = quantity - filled）；
- 在途唯一：同一订单重复 enqueue 返回既有行、只有一行；
- 终态后允许新行重试；
- 目标不存在/账号不符/已终态/无可撤数量 → fail-closed 抛错且不建行；
- 幂等键/观测 order_id 用 sha256 截断且长度符合列宽。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from futures_trading.common.settings import settings
from futures_trading.trading.application.execution import order_outbox as outbox
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    Order,
    OrderOutbox,
    TradeAccount,
)

pytestmark = pytest.mark.db

NOW = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)


@pytest.fixture
async def cancel_db(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> tuple[Database, int]:
    monkeypatch.setattr(outbox, "database", db)
    async with db.session() as session:
        account = TradeAccount(
            name="cancel-outbox-svc",
            broker_id="9999",
            user_id=f"cancel-outbox-{uuid.uuid4().hex[:8]}",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://a",
            trade_front="tcp://a",
            is_active=False,
        )
        session.add(account)
        await session.flush()
        account_id = int(account.id)
    return db, account_id


def _order(
    account_id: int,
    *,
    order_id: str = "o-cancel-1",
    status: str = "SUBMITTED",
    quantity: str = "5",
    filled: str = "2",
    instance_id: str = "manual",
) -> Order:
    return Order(
        order_id=order_id,
        idempotency_key=f"idem-{order_id}",
        account_id=account_id,
        instance_id=instance_id,
        contract="rb2701",
        symbol="rb",
        direction="LONG",
        offset="OPEN",
        quantity=Decimal(quantity),
        price_type="LIMIT",
        limit_price=Decimal("3500"),
        status=status,
        filled_quantity=Decimal(filled),
        order_ref="101",
        front_id=1,
        session_id=2,
    )


async def _enqueue(
    db: Database,
    *,
    account_id: int,
    order_id: str = "o-cancel-1",
    actor: str = "alice",
) -> tuple[OrderOutbox, bool]:
    async with db.session() as session:
        return await outbox.enqueue_cancel(
            session,
            outbox_id=f"ob-{uuid.uuid4().hex}",
            target_order_id=order_id,
            account_id=account_id,
            actor=actor,
            reason="risk off",
            now=NOW,
        )


async def _count(db: Database) -> int:
    async with db.session() as session:
        return int(
            (await session.execute(select(func.count(OrderOutbox.id)))).scalar_one()
        )


async def test_enqueue_cancel_copies_target_order_fields(
    cancel_db: tuple[Database, int],
) -> None:
    db, account_id = cancel_db
    async with db.session() as session:
        session.add(_order(account_id))

    row, created = await _enqueue(db, account_id=account_id)

    assert created is True
    assert row.command_type == outbox.COMMAND_CANCEL
    assert row.target_order_id == "o-cancel-1"
    assert row.status == outbox.STATUS_PENDING
    assert row.source == "MANUAL"
    assert row.instance_id == "manual"
    assert row.account_id == account_id
    # INV-O4A-3：quantity 是剩余可撤量（5 - 2），业务列从订单复制。
    assert row.quantity == Decimal("3")
    assert (row.contract, row.symbol, row.direction, row.offset) == (
        "rb2701",
        "rb",
        "LONG",
        "OPEN",
    )
    assert row.batch_id is None and row.leg_no == 0 and row.leg_count == 1
    assert row.expires_at == NOW + timedelta(seconds=settings.outbox_cancel_ttl_seconds)
    # §23.2.2：幂等键/观测 order_id 为 sha256 截断，长度符合列宽。
    assert row.idempotency_key.startswith("cancel:")
    assert len(row.idempotency_key) <= 64
    assert row.order_id.startswith("cancel-")
    assert len(row.order_id) <= 64
    assert len(row.outbox_id) <= 36
    payload = row.payload
    assert payload["command_type"] == "CANCEL"
    assert payload["target_order_id"] == "o-cancel-1"
    assert payload["idempotency_key"] == row.idempotency_key
    assert payload["account_id"] == account_id
    assert payload["actor"] == "alice"
    assert payload["reason"] == "risk off"


async def test_enqueue_cancel_strategy_source_follows_target_order(
    cancel_db: tuple[Database, int],
) -> None:
    db, account_id = cancel_db
    async with db.session() as session:
        session.add(_order(account_id, order_id="o-strategy", instance_id="si-1"))

    row, created = await _enqueue(db, account_id=account_id, order_id="o-strategy")

    assert created is True
    assert row.source == "STRATEGY"
    assert row.instance_id == "si-1"


async def test_enqueue_cancel_active_dedupe_returns_existing_row(
    cancel_db: tuple[Database, int],
) -> None:
    db, account_id = cancel_db
    async with db.session() as session:
        session.add(_order(account_id))

    first, first_created = await _enqueue(db, account_id=account_id)
    second, second_created = await _enqueue(db, account_id=account_id, actor="bob")

    assert first_created is True
    assert second_created is False
    assert second.outbox_id == first.outbox_id
    # 返回值是既有行，不覆盖原 actor/payload。
    assert second.payload["actor"] == "alice"
    assert await _count(db) == 1


async def test_enqueue_cancel_allows_new_row_after_terminal(
    cancel_db: tuple[Database, int],
) -> None:
    db, account_id = cancel_db
    async with db.session() as session:
        session.add(_order(account_id))

    first, _ = await _enqueue(db, account_id=account_id)
    assert await outbox.mark_ack(first.outbox_id, result_code="CANCEL_REQUESTED")

    second, created = await _enqueue(db, account_id=account_id, actor="bob")

    assert created is True
    assert second.outbox_id != first.outbox_id
    assert await _count(db) == 2


@pytest.mark.parametrize(
    ("status", "quantity", "filled", "account_delta"),
    [
        ("FILLED", "5", "5", 0),
        ("CANCELLED", "5", "0", 0),
        ("REJECTED", "5", "0", 0),
        ("SUBMITTED", "5", "5", 0),
        ("SUBMITTED", "5", "2", 1),
    ],
)
async def test_enqueue_cancel_fail_closed_without_writing_row(
    cancel_db: tuple[Database, int],
    status: str,
    quantity: str,
    filled: str,
    account_delta: int,
) -> None:
    db, account_id = cancel_db
    async with db.session() as session:
        session.add(
            _order(
                account_id,
                status=status,
                quantity=quantity,
                filled=filled,
            )
        )

    with pytest.raises(outbox.CancelTargetUnavailableError):
        await _enqueue(db, account_id=account_id + account_delta)
    assert await _count(db) == 0


async def test_enqueue_cancel_missing_target_is_rejected(
    cancel_db: tuple[Database, int],
) -> None:
    db, account_id = cancel_db

    with pytest.raises(outbox.CancelTargetUnavailableError, match="不存在"):
        await _enqueue(db, account_id=account_id, order_id="o-missing")
    assert await _count(db) == 0


async def test_enqueue_cancel_account_id_required(cancel_db: tuple[Database, int]) -> None:
    db, account_id = cancel_db
    async with db.session() as session:
        session.add(_order(account_id))
    with pytest.raises(ValueError, match="account_id"):
        async with db.session() as session:
            await outbox.enqueue_cancel(
                session,
                outbox_id=f"ob-{uuid.uuid4().hex}",
                target_order_id="o-cancel-1",
                account_id=0,
                actor="alice",
            )


async def test_enqueue_cancel_concurrent_single_active_row(
    cancel_db: tuple[Database, int],
) -> None:
    """INV-O4A-2：并发两次撤单只落一行，二者返回同一 outbox_id。"""
    db, account_id = cancel_db
    async with db.session() as session:
        session.add(_order(account_id))

    async def _one() -> tuple[str, bool]:
        async with db.session() as session:
            row, created = await outbox.enqueue_cancel(
                session,
                outbox_id=f"ob-{uuid.uuid4().hex}",
                target_order_id="o-cancel-1",
                account_id=account_id,
                actor="alice",
                now=NOW,
            )
            return row.outbox_id, created

    results = await asyncio.gather(_one(), _one())

    assert sum(1 for _outbox_id, created in results if created) == 1
    assert len({outbox_id for outbox_id, _created in results}) == 1
    assert await _count(db) == 1
