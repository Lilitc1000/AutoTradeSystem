"""outbox dispatcher（真实 PG，假 bus 发布）。

覆盖设计页 §6/§12.1：
- 抢占后 publish 成功 → PUBLISHED，lease 清除；
- publish 失败 → PENDING + 退避 + attempt 递增；
- 过期行绝不发布 → EXPIRED；
- PUBLISHED ack 超时 → PENDING 重发；attempt/年龄耗尽 → DEAD；
- payload 与行账号/身份不一致 → DEAD，不发布（INV-O7/O14）；
- 失联 lease 回收后可重新抢占；
- 两轮并发只发布一次（SKIP LOCKED）。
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

from futures_trading.common.settings import settings
from futures_trading.trading.application.execution import order_outbox as outbox
from futures_trading.trading.application.execution import order_outbox_dispatch as dispatch
from futures_trading.trading.application.execution.order_projection import RESERVATION_REASON
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    Order,
    OrderOutbox,
    TradeAccount,
)

pytestmark = pytest.mark.db

NOW = datetime(2026, 11, 22, 10, 0, tzinfo=UTC)
LEASE = "dispatcher-test"


@pytest.fixture
async def dispatch_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> tuple[Database, int]:
    monkeypatch.setattr(outbox, "database", db)
    async with db.session() as session:
        account = TradeAccount(
            name="outbox-dispatch",
            broker_id="9999",
            user_id=f"outbox-dispatch-{uuid.uuid4().hex[:8]}",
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


async def _enqueue(account_id: int, **overrides: Any) -> OrderOutbox:
    values: dict[str, Any] = {
        "outbox_id": f"ob-{uuid.uuid4().hex}",
        "source": "MANUAL",
        "account_id": account_id,
        "instance_id": "manual",
        "idempotency_key": f"idem-{uuid.uuid4().hex}",
        "contract": "rb2701",
        "symbol": "rb",
        "direction": "LONG",
        "offset": "OPEN",
        "quantity": Decimal("1"),
        "payload": {"price_type": "LIMIT", "limit_price": "3500"},
        "expires_at": NOW + timedelta(seconds=60),
        "signal_id": "manual-dispatch",
        "now": NOW,
    }
    values.update(overrides)
    return await outbox.enqueue(**values)


async def _load(db: Database, outbox_id: str) -> OrderOutbox:
    async with db.session() as session:
        return (await session.execute(select(OrderOutbox).where(OrderOutbox.outbox_id == outbox_id))).scalar_one()


async def _mark_published(
    db: Database,
    outbox_id: str,
    *,
    attempt_count: int = 1,
    last_published_at: datetime | None = None,
) -> None:
    async with db.session() as session:
        await session.execute(
            update(OrderOutbox)
            .where(OrderOutbox.outbox_id == outbox_id)
            .values(
                status=outbox.STATUS_PUBLISHED,
                attempt_count=attempt_count,
                last_published_at=last_published_at or NOW,
            )
        )


async def test_dispatch_publishes_pending_and_marks_published(
    dispatch_db: tuple[Database, int],
) -> None:
    db, account_id = dispatch_db
    row = await _enqueue(account_id)
    published: list[dict[str, Any]] = []

    async def publish(payload: dict[str, Any]) -> None:
        published.append(payload)

    stats = await dispatch.dispatch_once(publish=publish, lease_owner=LEASE, now=NOW + timedelta(seconds=1))

    assert stats.claimed == 1
    assert stats.published == 1
    assert len(published) == 1
    assert published[0]["outbox_id"] == row.outbox_id
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_PUBLISHED
    assert stored.lease_owner is None
    assert stored.last_published_at is not None
    assert stored.attempt_count == 1


async def test_dispatch_publish_failure_backs_off(
    dispatch_db: tuple[Database, int],
) -> None:
    db, account_id = dispatch_db
    row = await _enqueue(account_id)

    async def publish(_payload: dict[str, Any]) -> None:
        raise ConnectionError("redis down")

    stats = await dispatch.dispatch_once(publish=publish, lease_owner=LEASE, now=NOW + timedelta(seconds=1))

    assert stats.publish_failed == 1
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_PENDING
    assert stored.attempt_count == 1
    assert stored.next_attempt_at > NOW + timedelta(seconds=1)
    assert stored.lease_owner is None
    assert "ConnectionError" in str(stored.last_error)


async def test_dispatch_expires_due_without_publish(
    dispatch_db: tuple[Database, int],
) -> None:
    db, account_id = dispatch_db
    row = await _enqueue(account_id, expires_at=NOW - timedelta(seconds=1))
    published: list[dict[str, Any]] = []

    async def publish(payload: dict[str, Any]) -> None:
        published.append(payload)

    stats = await dispatch.dispatch_once(publish=publish, lease_owner=LEASE, now=NOW)

    assert stats.expired == 1
    assert stats.claimed == 0
    assert published == []
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_EXPIRED
    assert stored.result_code == "ORDER_EXPIRED"


async def test_dispatch_notifies_expired_rows_without_publishing_them(
    dispatch_db: tuple[Database, int],
) -> None:
    db, account_id = dispatch_db
    row = await _enqueue(account_id, expires_at=NOW - timedelta(seconds=1))
    published: list[dict[str, Any]] = []
    notified: list[OrderOutbox] = []

    async def publish(payload: dict[str, Any]) -> None:
        published.append(payload)

    async def notify_expired(expired_row: OrderOutbox) -> None:
        notified.append(expired_row)

    stats = await dispatch.dispatch_once(
        publish=publish,
        lease_owner=LEASE,
        now=NOW,
        notify_expired=notify_expired,
    )

    assert stats.expired == 1
    assert stats.claimed == 0
    assert published == []
    assert [item.outbox_id for item in notified] == [row.outbox_id]
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_EXPIRED


async def test_dispatch_expiry_notifier_failure_does_not_block_pending_publish(
    dispatch_db: tuple[Database, int],
) -> None:
    db, account_id = dispatch_db
    expired = await _enqueue(account_id, expires_at=NOW - timedelta(seconds=1))
    pending = await _enqueue(account_id, expires_at=NOW + timedelta(seconds=60))
    published: list[dict[str, Any]] = []

    async def publish(payload: dict[str, Any]) -> None:
        published.append(payload)

    async def notify_expired(_row: OrderOutbox) -> None:
        raise RuntimeError("notify failed")

    stats = await dispatch.dispatch_once(
        publish=publish,
        lease_owner=LEASE,
        now=NOW,
        notify_expired=notify_expired,
    )

    assert stats.expired == 1
    assert stats.claimed == 1
    assert stats.published == 1
    assert [item["outbox_id"] for item in published] == [pending.outbox_id]
    assert (await _load(db, expired.outbox_id)).status == outbox.STATUS_EXPIRED
    assert (await _load(db, pending.outbox_id)).status == outbox.STATUS_PUBLISHED


async def test_dispatch_ack_timeout_requeues_published(
    dispatch_db: tuple[Database, int],
) -> None:
    db, account_id = dispatch_db
    row = await _enqueue(account_id)
    await _mark_published(db, row.outbox_id, attempt_count=1, last_published_at=NOW - timedelta(seconds=30))
    published: list[dict[str, Any]] = []

    async def publish(payload: dict[str, Any]) -> None:
        published.append(payload)

    stats = await dispatch.dispatch_once(
        publish=publish,
        lease_owner=LEASE,
        now=NOW,
        ack_timeout_seconds=10,
    )

    assert stats.ack_timeout_requeued == 1
    # 回收后同一轮可被重新抢占（重发），attempt 继续递增。
    assert stats.claimed == 1
    assert len(published) == 1
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_PUBLISHED
    # 初始 1 → ack 超时 +1 → 本轮重新 claim +1
    assert stored.attempt_count == 3


async def test_dispatch_ack_timeout_exhausted_marks_dead(
    dispatch_db: tuple[Database, int],
) -> None:
    db, account_id = dispatch_db
    row = await _enqueue(account_id)
    await _mark_published(
        db,
        row.outbox_id,
        attempt_count=20,
        last_published_at=NOW - timedelta(seconds=30),
    )
    published: list[dict[str, Any]] = []

    async def publish(payload: dict[str, Any]) -> None:
        published.append(payload)

    stats = await dispatch.dispatch_once(
        publish=publish,
        lease_owner=LEASE,
        now=NOW,
        ack_timeout_seconds=10,
        max_attempts=20,
    )

    assert stats.ack_timeout_dead == 1
    assert published == []
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_DEAD
    assert stored.result_code == "MAX_ATTEMPTS"


async def test_dispatch_account_mismatch_marks_dead_without_publish(
    dispatch_db: tuple[Database, int],
) -> None:
    db, account_id = dispatch_db
    row = await _enqueue(account_id)
    async with db.session() as session:
        await session.execute(
            update(OrderOutbox)
            .where(OrderOutbox.outbox_id == row.outbox_id)
            .values(payload={**row.payload, "account_id": account_id + 999})
        )
    published: list[dict[str, Any]] = []

    async def publish(payload: dict[str, Any]) -> None:
        published.append(payload)

    stats = await dispatch.dispatch_once(publish=publish, lease_owner=LEASE, now=NOW + timedelta(seconds=1))

    assert stats.dead == 1
    assert published == []
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_DEAD
    assert stored.result_code == dispatch.ACCOUNT_MISMATCH


async def test_dispatch_missing_payload_marks_dead(
    dispatch_db: tuple[Database, int],
) -> None:
    db, account_id = dispatch_db
    row = await _enqueue(account_id)
    async with db.session() as session:
        await session.execute(update(OrderOutbox).where(OrderOutbox.outbox_id == row.outbox_id).values(payload={}))
    published: list[dict[str, Any]] = []

    async def publish(payload: dict[str, Any]) -> None:
        published.append(payload)

    stats = await dispatch.dispatch_once(publish=publish, lease_owner=LEASE, now=NOW + timedelta(seconds=1))

    assert stats.dead == 1
    assert published == []
    stored = await _load(db, row.outbox_id)
    assert stored.result_code == dispatch.PAYLOAD_MISSING


async def test_dispatch_reclaims_expired_lease(
    dispatch_db: tuple[Database, int],
) -> None:
    db, account_id = dispatch_db
    row = await _enqueue(account_id)
    async with db.session() as session:
        await session.execute(
            update(OrderOutbox)
            .where(OrderOutbox.outbox_id == row.outbox_id)
            .values(
                status=outbox.STATUS_CLAIMED,
                lease_owner="dead-dispatcher",
                lease_expires_at=NOW - timedelta(seconds=1),
                attempt_count=1,
            )
        )
    published: list[dict[str, Any]] = []

    async def publish(payload: dict[str, Any]) -> None:
        published.append(payload)

    stats = await dispatch.dispatch_once(publish=publish, lease_owner=LEASE, now=NOW)

    assert stats.leases_released == 1
    assert stats.claimed == 1
    assert len(published) == 1
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_PUBLISHED
    assert stored.attempt_count == 2


async def test_concurrent_dispatch_publishes_once(
    dispatch_db: tuple[Database, int],
) -> None:
    db, account_id = dispatch_db
    row = await _enqueue(account_id)
    published: list[dict[str, Any]] = []

    async def publish(payload: dict[str, Any]) -> None:
        published.append(payload)
        await asyncio.sleep(0)

    await asyncio.gather(
        dispatch.dispatch_once(publish=publish, lease_owner=f"{LEASE}-a", now=NOW),
        dispatch.dispatch_once(publish=publish, lease_owner=f"{LEASE}-b", now=NOW),
    )

    assert len(published) == 1
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_PUBLISHED


async def test_dispatch_loop_exits_on_stop(
    dispatch_db: tuple[Database, int],
) -> None:
    db, account_id = dispatch_db
    row = await _enqueue(account_id, expires_at=datetime.now(UTC) + timedelta(seconds=60))
    published: list[dict[str, Any]] = []
    stop = asyncio.Event()

    async def publish(payload: dict[str, Any]) -> None:
        published.append(payload)
        stop.set()

    await asyncio.wait_for(
        dispatch.outbox_dispatch_loop(
            publish=publish,
            stop=stop,
            lease_owner=LEASE,
            logger=logging.getLogger("test-outbox-dispatch"),
            poll_seconds=0.05,
        ),
        timeout=5,
    )

    assert stop.is_set()
    assert [item["outbox_id"] for item in published] == [row.outbox_id]
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_PUBLISHED


def test_default_ack_timeout_exceeds_market_execution_budget() -> None:
    """默认 ack 超时必须大于 MARKET 追单最坏耗时（4×(3+2)≈20s）。"""
    assert settings.outbox_ack_timeout_seconds >= 30


async def test_dispatch_ack_timeout_with_submitted_order_converges_acked(
    dispatch_db: tuple[Database, int],
) -> None:
    """超时但订单已下发：收敛 ACKED（不重发、不 DEAD，orders 仍一行）。"""
    db, account_id = dispatch_db
    row = await _enqueue(account_id)
    await _mark_published(db, row.outbox_id, attempt_count=1, last_published_at=NOW - timedelta(seconds=30))
    async with db.session() as session:
        session.add(
            Order(
                order_id=row.order_id,
                idempotency_key=row.idempotency_key,
                account_id=account_id,
                instance_id="manual",
                signal_id=row.signal_id,
                contract=row.contract,
                symbol=row.symbol,
                direction="LONG",
                offset="OPEN",
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal("3500"),
                status="SUBMITTED",
                order_ref="ref-1",
            )
        )
    published: list[dict[str, Any]] = []

    async def publish(payload: dict[str, Any]) -> None:
        published.append(payload)

    stats = await dispatch.dispatch_once(
        publish=publish,
        lease_owner=LEASE,
        now=NOW,
        ack_timeout_seconds=10,
    )

    assert stats.ack_timeout_acked == 1
    assert stats.ack_timeout_requeued == 0
    assert stats.ack_timeout_dead == 0
    assert published == []
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_ACKED
    assert stored.result_code == "DUPLICATE_SUPPRESSED"
    async with db.session() as session:
        assert int((await session.execute(select(func.count(Order.id)))).scalar_one()) == 1


async def test_dispatch_ack_timeout_with_reservation_skips_requeue(
    dispatch_db: tuple[Database, int],
) -> None:
    """超时但订单仍是占位行：跳过本轮，不重发也不判 DEAD。"""
    db, account_id = dispatch_db
    row = await _enqueue(account_id)
    await _mark_published(db, row.outbox_id, attempt_count=1, last_published_at=NOW - timedelta(seconds=30))
    async with db.session() as session:
        session.add(
            Order(
                order_id=row.order_id,
                idempotency_key=row.idempotency_key,
                account_id=account_id,
                instance_id="manual",
                signal_id=row.signal_id,
                contract=row.contract,
                symbol=row.symbol,
                direction="LONG",
                offset="OPEN",
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal("3500"),
                status="PENDING",
                reject_reason=RESERVATION_REASON,
            )
        )
    published: list[dict[str, Any]] = []

    async def publish(payload: dict[str, Any]) -> None:
        published.append(payload)

    stats = await dispatch.dispatch_once(
        publish=publish,
        lease_owner=LEASE,
        now=NOW,
        ack_timeout_seconds=10,
    )

    assert stats.ack_timeout_acked == 0
    assert stats.ack_timeout_requeued == 0
    assert stats.ack_timeout_dead == 0
    assert stats.claimed == 0
    assert published == []
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_PUBLISHED


async def test_dispatch_ack_timeout_reservation_past_max_age_goes_dead(
    dispatch_db: tuple[Database, int],
) -> None:
    """占位超过最大年龄仍无下发证据：走原 DEAD 兜底，避免永久悬空。"""
    db, account_id = dispatch_db
    row = await _enqueue(account_id, now=NOW - timedelta(seconds=301))
    await _mark_published(db, row.outbox_id, attempt_count=1, last_published_at=NOW - timedelta(seconds=30))
    async with db.session() as session:
        session.add(
            Order(
                order_id=row.order_id,
                idempotency_key=row.idempotency_key,
                account_id=account_id,
                instance_id="manual",
                signal_id=row.signal_id,
                contract=row.contract,
                symbol=row.symbol,
                direction="LONG",
                offset="OPEN",
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal("3500"),
                status="PENDING",
                reject_reason=RESERVATION_REASON,
            )
        )
    published: list[dict[str, Any]] = []

    async def publish(payload: dict[str, Any]) -> None:
        published.append(payload)

    stats = await dispatch.dispatch_once(
        publish=publish,
        lease_owner=LEASE,
        now=NOW,
        ack_timeout_seconds=10,
        max_age_seconds=300,
    )

    assert stats.ack_timeout_dead == 1
    assert stats.ack_timeout_requeued == 0
    assert published == []
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_DEAD
