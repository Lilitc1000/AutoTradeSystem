"""O4-A：outbox dispatcher 的 CANCEL 路由与年龄隔离（真实 PG，假 bus）。

覆盖设计页 §23.6 / INV-O4A-6：
- ORDER 行仍投递 ``publish``，CANCEL 行只投递 ``publish_cancel``；
- CANCEL payload 类型/目标不一致 → DEAD，绝不跨类型转发；
- CANCEL ack 超时按 ``OUTBOX_CANCEL_MAX_AGE_SECONDS`` 判 DEAD（默认 1800s），
  不被 ORDER 的 300s 提前判死；
- CANCEL 行不进入 orders 幂等收敛（即使存在同 idempotency_key 的订单）。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select, update

from futures_trading.trading.application.execution import order_outbox as outbox
from futures_trading.trading.application.execution import order_outbox_dispatch as dispatch
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    Order,
    OrderOutbox,
    TradeAccount,
)

pytestmark = pytest.mark.db

NOW = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
LEASE = "dispatch-cancel-test"


@pytest.fixture
async def dispatch_cancel_db(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> tuple[Database, int]:
    monkeypatch.setattr(outbox, "database", db)
    async with db.session() as session:
        account = TradeAccount(
            name="dispatch-cancel",
            broker_id="9999",
            user_id=f"dispatch-cancel-{uuid.uuid4().hex[:8]}",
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
        session.add(
            Order(
                order_id="o-dispatch-cancel",
                idempotency_key="idem-dispatch-cancel",
                account_id=account_id,
                instance_id="manual",
                contract="rb2701",
                symbol="rb",
                direction="LONG",
                offset="OPEN",
                quantity=Decimal("5"),
                price_type="LIMIT",
                limit_price=Decimal("3500"),
                status="SUBMITTED",
                filled_quantity=Decimal("2"),
                order_ref="101",
                front_id=1,
                session_id=2,
            )
        )
    return db, account_id


async def _enqueue_cancel(db: Database, account_id: int) -> OrderOutbox:
    async with db.session() as session:
        row, _ = await outbox.enqueue_cancel(
            session,
            outbox_id=f"ob-{uuid.uuid4().hex}",
            target_order_id="o-dispatch-cancel",
            account_id=account_id,
            actor="alice",
            now=NOW,
        )
        return row


async def _load(db: Database, outbox_id: str) -> OrderOutbox:
    async with db.session() as session:
        return (
            await session.execute(
                select(OrderOutbox).where(OrderOutbox.outbox_id == outbox_id)
            )
        ).scalar_one()


async def _mark_published(
    db: Database,
    outbox_id: str,
    *,
    created_at: datetime,
    last_published_at: datetime,
    attempt_count: int = 1,
) -> None:
    async with db.session() as session:
        await session.execute(
            update(OrderOutbox)
            .where(OrderOutbox.outbox_id == outbox_id)
            .values(
                status=outbox.STATUS_PUBLISHED,
                created_at=created_at,
                last_published_at=last_published_at,
                attempt_count=attempt_count,
            )
        )


async def test_dispatch_routes_cancel_to_publish_cancel(
    dispatch_cancel_db: tuple[Database, int],
) -> None:
    db, account_id = dispatch_cancel_db
    row = await _enqueue_cancel(db, account_id)
    orders_published: list[dict[str, Any]] = []
    cancels_published: list[dict[str, Any]] = []

    async def publish(payload: dict[str, Any]) -> None:
        orders_published.append(payload)

    async def publish_cancel(payload: dict[str, Any]) -> None:
        cancels_published.append(payload)

    stats = await dispatch.dispatch_once(
        publish=publish,
        publish_cancel=publish_cancel,
        lease_owner=LEASE,
        now=NOW,
    )

    assert stats.claimed == 1
    assert stats.published == 1
    assert orders_published == []
    assert len(cancels_published) == 1
    assert cancels_published[0]["command_type"] == "CANCEL"
    assert cancels_published[0]["target_order_id"] == "o-dispatch-cancel"
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_PUBLISHED


async def test_dispatch_order_still_uses_publish(
    dispatch_cancel_db: tuple[Database, int],
) -> None:
    db, account_id = dispatch_cancel_db
    order_row = await outbox.enqueue(
        outbox_id=f"ob-{uuid.uuid4().hex}",
        source="MANUAL",
        account_id=account_id,
        instance_id="manual",
        idempotency_key=f"idem-{uuid.uuid4().hex}",
        contract="rb2701",
        symbol="rb",
        direction="LONG",
        offset="OPEN",
        quantity=Decimal("1"),
        payload={"price_type": "LIMIT", "limit_price": "3500"},
        expires_at=NOW + timedelta(seconds=60),
        now=NOW,
    )
    orders_published: list[dict[str, Any]] = []
    cancels_published: list[dict[str, Any]] = []

    async def publish(payload: dict[str, Any]) -> None:
        orders_published.append(payload)

    async def publish_cancel(payload: dict[str, Any]) -> None:
        cancels_published.append(payload)

    await dispatch.dispatch_once(
        publish=publish,
        publish_cancel=publish_cancel,
        lease_owner=LEASE,
        now=NOW,
    )

    assert len(orders_published) == 1
    assert cancels_published == []
    stored = await _load(db, order_row.outbox_id)
    assert stored.status == outbox.STATUS_PUBLISHED


async def test_dispatch_cancel_payload_type_mismatch_marks_dead(
    dispatch_cancel_db: tuple[Database, int],
) -> None:
    db, account_id = dispatch_cancel_db
    row = await _enqueue_cancel(db, account_id)
    async with db.session() as session:
        await session.execute(
            update(OrderOutbox)
            .where(OrderOutbox.outbox_id == row.outbox_id)
            .values(payload={**row.payload, "command_type": "ORDER"})
        )
    cancels_published: list[dict[str, Any]] = []

    async def publish(_payload: dict[str, Any]) -> None:
        raise AssertionError("CANCEL 行不得走 publish")

    async def publish_cancel(payload: dict[str, Any]) -> None:
        cancels_published.append(payload)

    stats = await dispatch.dispatch_once(
        publish=publish,
        publish_cancel=publish_cancel,
        lease_owner=LEASE,
        now=NOW,
    )

    assert stats.dead == 1
    assert cancels_published == []
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_DEAD
    assert stored.result_code == dispatch.COMMAND_TYPE_MISMATCH


async def test_dispatch_cancel_target_mismatch_marks_dead(
    dispatch_cancel_db: tuple[Database, int],
) -> None:
    db, account_id = dispatch_cancel_db
    row = await _enqueue_cancel(db, account_id)
    async with db.session() as session:
        await session.execute(
            update(OrderOutbox)
            .where(OrderOutbox.outbox_id == row.outbox_id)
            .values(payload={**row.payload, "target_order_id": "o-other"})
        )

    async def publish(_payload: dict[str, Any]) -> None:
        raise AssertionError("毒 payload 不得发布")

    async def publish_cancel(_payload: dict[str, Any]) -> None:
        raise AssertionError("毒 payload 不得发布")

    stats = await dispatch.dispatch_once(
        publish=publish,
        publish_cancel=publish_cancel,
        lease_owner=LEASE,
        now=NOW,
    )

    assert stats.dead == 1
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_DEAD
    assert stored.result_code == dispatch.TARGET_MISMATCH


async def test_dispatch_cancel_ack_timeout_uses_cancel_max_age(
    dispatch_cancel_db: tuple[Database, int],
) -> None:
    """CANCEL 超过 ORDER 的 300s 年龄但未到 1800s → 重发而非 DEAD。"""
    db, account_id = dispatch_cancel_db
    row = await _enqueue_cancel(db, account_id)
    await _mark_published(
        db,
        row.outbox_id,
        created_at=NOW - timedelta(seconds=1200),
        last_published_at=NOW - timedelta(seconds=31),
    )

    cancels_published: list[dict[str, Any]] = []

    async def publish(_payload: dict[str, Any]) -> None:
        raise AssertionError("CANCEL 行不得走 publish")

    async def publish_cancel(payload: dict[str, Any]) -> None:
        cancels_published.append(payload)

    stats = await dispatch.dispatch_once(
        publish=publish,
        publish_cancel=publish_cancel,
        lease_owner=LEASE,
        now=NOW,
    )

    # 未到 CANCEL 年龄上限：超时回收为 PENDING 后同一轮可立即重发，绝不 DEAD。
    assert stats.ack_timeout_dead == 0
    assert stats.ack_timeout_requeued == 1
    assert len(cancels_published) == 1
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_PUBLISHED
    assert stored.attempt_count == 3


async def test_dispatch_cancel_ack_timeout_past_cancel_max_age_goes_dead(
    dispatch_cancel_db: tuple[Database, int],
) -> None:
    db, account_id = dispatch_cancel_db
    row = await _enqueue_cancel(db, account_id)
    await _mark_published(
        db,
        row.outbox_id,
        created_at=NOW - timedelta(seconds=1801),
        last_published_at=NOW - timedelta(seconds=31),
    )

    async def publish(_payload: dict[str, Any]) -> None:
        raise AssertionError("DEAD 行不得投递")

    async def publish_cancel(_payload: dict[str, Any]) -> None:
        raise AssertionError("DEAD 行不得投递")

    stats = await dispatch.dispatch_once(
        publish=publish,
        publish_cancel=publish_cancel,
        lease_owner=LEASE,
        now=NOW,
    )

    assert stats.ack_timeout_dead == 1
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_DEAD
    assert stored.result_code == "MAX_ATTEMPTS"


async def test_cancel_row_skips_orders_idempotency_convergence(
    dispatch_cancel_db: tuple[Database, int],
) -> None:
    """CANCEL 行的 idempotency_key 即使撞上 orders 行，也不得被收敛 ACKED。"""
    db, account_id = dispatch_cancel_db
    row = await _enqueue_cancel(db, account_id)
    async with db.session() as session:
        session.add(
            Order(
                order_id="o-shadow",
                idempotency_key=row.idempotency_key,
                account_id=account_id,
                instance_id="manual",
                contract="rb2701",
                symbol="rb",
                direction="LONG",
                offset="OPEN",
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal("3500"),
                status="SUBMITTED",
                filled_quantity=Decimal("0"),
                order_ref="999",
            )
        )
    await _mark_published(
        db,
        row.outbox_id,
        created_at=NOW - timedelta(seconds=100),
        last_published_at=NOW - timedelta(seconds=31),
    )

    cancels_published: list[dict[str, Any]] = []

    async def publish(_payload: dict[str, Any]) -> None:
        raise AssertionError("CANCEL 行不得走 publish")

    async def publish_cancel(payload: dict[str, Any]) -> None:
        cancels_published.append(payload)

    stats = await dispatch.dispatch_once(
        publish=publish,
        publish_cancel=publish_cancel,
        lease_owner=LEASE,
        now=NOW,
    )

    # 即使存在同 key 的 orders 行，CANCEL 也不走 DUPLICATE_SUPPRESSED 收敛。
    assert stats.ack_timeout_acked == 0
    assert stats.ack_timeout_requeued == 1
    assert len(cancels_published) == 1
    stored = await _load(db, row.outbox_id)
    assert stored.status != outbox.STATUS_ACKED


async def test_dispatch_cancel_without_publish_callback_marks_dead(
    dispatch_cancel_db: tuple[Database, int],
) -> None:
    """配置缺失（未传 publish_cancel）→ 毒 payload 转 DEAD，绝不误投 ORDER。"""
    db, account_id = dispatch_cancel_db
    row = await _enqueue_cancel(db, account_id)

    async def publish(_payload: dict[str, Any]) -> None:
        raise AssertionError("CANCEL 行不得走 publish")

    stats = await dispatch.dispatch_once(
        publish=publish,
        lease_owner=LEASE,
        now=NOW,
    )

    assert stats.dead == 1
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_DEAD
    assert stored.result_code == dispatch.PUBLISH_CANCEL_MISSING
