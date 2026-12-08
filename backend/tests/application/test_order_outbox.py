"""O1-A：order_outbox 应用服务骨架（真实 PG，假 DB 注入）。

覆盖设计页 §5 状态机与 §12.1 相关项：
- enqueue 写 PENDING + payload 信封 + 幂等键不覆盖；
- claim ``FOR UPDATE SKIP LOCKED`` 并发只抢一次、lease 过期可重抢；
- publish 成功/失败（退避）与重试耗尽 DEAD；
- ack/reject 终态不被重复覆盖；
- 过期不投递（claim 前先 EXPIRED）；
- 终态清理只删终态，DEAD 手工重放只认 DEAD。

不触碰 Redis/CTP/orders：本批服务不被任何生产路径调用。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select, update

from futures_trading.trading.application.execution import order_outbox as outbox
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    OrderOutbox,
    TradeAccount,
)

pytestmark = pytest.mark.db

NOW = datetime(2026, 11, 22, 10, 0, tzinfo=UTC)


@pytest.fixture
async def outbox_db(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> tuple[Database, int]:
    """把服务绑到测试库，并建一个生产端账号（producer 必须非空）。"""
    monkeypatch.setattr(outbox, "database", db)
    async with db.session() as session:
        account = TradeAccount(
            name="outbox-svc",
            broker_id="9999",
            user_id=f"outbox-svc-{uuid.uuid4().hex[:8]}",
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


def _enqueue_kwargs(account_id: int, **overrides: Any) -> dict[str, Any]:
    key = overrides.pop("idempotency_key", f"idem-{uuid.uuid4().hex}")
    values: dict[str, Any] = {
        "outbox_id": f"ob-{uuid.uuid4().hex}",
        "source": "MANUAL",
        "account_id": account_id,
        "instance_id": "manual",
        "idempotency_key": key,
        "contract": "rb2701",
        "symbol": "rb",
        "direction": "LONG",
        "offset": "OPEN",
        "quantity": Decimal("1"),
        "payload": {"price_type": "LIMIT", "limit_price": "3500"},
        "expires_at": NOW + timedelta(seconds=60),
        "signal_id": "manual-test",
        "now": NOW,
    }
    values.update(overrides)
    return values


async def _enqueue(account_id: int, **overrides: Any) -> OrderOutbox:
    return await outbox.enqueue(**_enqueue_kwargs(account_id, **overrides))


async def _load(db: Database, outbox_id: str) -> OrderOutbox:
    async with db.session() as session:
        row = (
            await session.execute(
                select(OrderOutbox).where(OrderOutbox.outbox_id == outbox_id)
            )
        ).scalar_one()
        return row


async def _count(db: Database) -> int:
    async with db.session() as session:
        return int((await session.execute(select(func.count(OrderOutbox.id)))).scalar_one())


async def test_enqueue_writes_pending_and_envelope(
    outbox_db: tuple[Database, int],
) -> None:
    db, account_id = outbox_db
    row = await _enqueue(account_id)

    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_PENDING
    assert stored.attempt_count == 0
    assert stored.leg_no == 0 and stored.leg_count == 1
    assert stored.order_id == f"manual-{stored.idempotency_key}"
    assert stored.account_id == account_id
    assert stored.next_attempt_at == NOW
    # §4.3：payload 必须携带 outbox 元字段而不是只留业务字段。
    assert stored.payload["outbox_id"] == stored.outbox_id
    assert stored.payload["idempotency_key"] == stored.idempotency_key
    assert stored.payload["account_id"] == account_id
    assert stored.payload["price_type"] == "LIMIT"


async def test_enqueue_is_idempotent_and_does_not_overwrite(
    outbox_db: tuple[Database, int],
) -> None:
    db, account_id = outbox_db
    first = await _enqueue(account_id, idempotency_key="same-key")
    # producer 重试不得复活终态行（设计 §9.4）。
    await outbox.mark_dead(first.outbox_id, result_code="POISON", now=NOW)
    second = await _enqueue(account_id, idempotency_key="same-key")

    assert second.id == first.id
    assert second.outbox_id == first.outbox_id
    assert second.status == outbox.STATUS_DEAD
    assert await _count(db) == 1


async def test_enqueue_rejects_account_mismatch_and_invalid_quantity(
    outbox_db: tuple[Database, int],
) -> None:
    _, account_id = outbox_db
    with pytest.raises(ValueError, match="account_id"):
        await _enqueue(account_id, payload={"account_id": account_id + 1})
    with pytest.raises(ValueError, match="quantity"):
        await _enqueue(account_id, quantity=Decimal("0"))
    with pytest.raises(ValueError, match="带时区"):
        await _enqueue(account_id, expires_at=datetime(2026, 11, 22, 10, 0))


async def test_concurrent_claim_only_claims_once(
    outbox_db: tuple[Database, int],
) -> None:
    db, account_id = outbox_db
    row = await _enqueue(account_id)

    batches = await asyncio.gather(
        outbox.claim(lease_owner="dispatcher-a", now=NOW),
        outbox.claim(lease_owner="dispatcher-b", now=NOW),
    )
    claimed = [item for batch in batches for item in batch]

    assert len(claimed) == 1
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_CLAIMED
    assert stored.attempt_count == 1
    assert stored.lease_owner in {"dispatcher-a", "dispatcher-b"}
    assert stored.lease_expires_at == NOW + timedelta(seconds=30)


async def test_expired_lease_is_reclaimed(
    outbox_db: tuple[Database, int],
) -> None:
    db, account_id = outbox_db
    row = await _enqueue(account_id)

    assert len(await outbox.claim(lease_owner="dispatcher-a", lease_seconds=1, now=NOW)) == 1
    later = NOW + timedelta(seconds=2)
    reclaimed = await outbox.claim(lease_owner="dispatcher-b", lease_seconds=30, now=later)

    assert [item.outbox_id for item in reclaimed] == [row.outbox_id]
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_CLAIMED
    assert stored.attempt_count == 2
    assert stored.lease_owner == "dispatcher-b"


async def test_publish_success_and_retry_backoff(
    outbox_db: tuple[Database, int],
) -> None:
    db, account_id = outbox_db
    ok = await _enqueue(account_id)
    retry = await _enqueue(account_id)

    await outbox.claim(lease_owner="dispatcher", now=NOW)
    assert await outbox.mark_published(ok.outbox_id, lease_owner="dispatcher", now=NOW) is True
    published = await _load(db, ok.outbox_id)
    assert published.status == outbox.STATUS_PUBLISHED
    assert published.last_published_at == NOW
    assert published.lease_owner is None

    await outbox.claim(lease_owner="dispatcher", now=NOW)
    assert (
        await outbox.mark_publish_failed(
            retry.outbox_id,
            error="REDIS_UNAVAILABLE",
            lease_owner="dispatcher",
            delay_seconds=5,
            now=NOW,
        )
        is True
    )
    retried = await _load(db, retry.outbox_id)
    assert retried.status == outbox.STATUS_PENDING
    assert retried.attempt_count == 1
    assert retried.next_attempt_at == NOW + timedelta(seconds=5)
    assert retried.last_error == "REDIS_UNAVAILABLE"
    assert retried.lease_owner is None


async def test_retry_exhaustion_marks_dead(
    outbox_db: tuple[Database, int],
) -> None:
    db, account_id = outbox_db
    row = await _enqueue(account_id)
    await outbox.claim(lease_owner="dispatcher", now=NOW)

    assert (
        await outbox.mark_publish_failed(
            row.outbox_id,
            error="REDIS_UNAVAILABLE",
            max_attempts=1,
            now=NOW,
        )
        is True
    )
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_DEAD
    assert stored.terminal_at == NOW
    assert stored.result_code == "MAX_ATTEMPTS"


async def test_ack_and_reject_terminal_states_are_not_overwritten(
    outbox_db: tuple[Database, int],
) -> None:
    db, account_id = outbox_db
    acked = await _enqueue(account_id)
    rejected = await _enqueue(account_id)
    await outbox.claim(lease_owner="dispatcher", now=NOW)
    await outbox.mark_published(acked.outbox_id, now=NOW)
    await outbox.mark_published(rejected.outbox_id, now=NOW)

    assert await outbox.mark_ack(acked.outbox_id, result_code="EXECUTED", now=NOW) is True
    assert await outbox.mark_ack(acked.outbox_id, result_code="OTHER", now=NOW) is False
    assert await outbox.mark_reject(acked.outbox_id, result_code="R10_LIMIT", now=NOW) is False
    stored_ack = await _load(db, acked.outbox_id)
    assert stored_ack.status == outbox.STATUS_ACKED
    assert stored_ack.result_code == "EXECUTED"
    # O1-P1：ACK 是“出口已受理”的唯一时间证据，必须落 last_ack_at。
    assert stored_ack.last_ack_at == NOW

    assert await outbox.mark_reject(rejected.outbox_id, result_code="R10_LIMIT", now=NOW) is True
    assert await outbox.mark_reject(rejected.outbox_id, result_code="OTHER", now=NOW) is False
    assert await outbox.mark_dead(rejected.outbox_id, result_code="X", now=NOW) is False
    stored_reject = await _load(db, rejected.outbox_id)
    assert stored_reject.status == outbox.STATUS_REJECTED
    assert stored_reject.result_code == "R10_LIMIT"


async def test_expired_rows_are_not_claimed(
    outbox_db: tuple[Database, int],
) -> None:
    db, account_id = outbox_db
    row = await _enqueue(account_id, expires_at=NOW - timedelta(seconds=1))

    assert await outbox.claim(lease_owner="dispatcher", now=NOW) == []
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_EXPIRED
    assert stored.attempt_count == 0
    assert stored.lease_owner is None


async def test_purge_terminal_only_deletes_expired_terminal_rows(
    outbox_db: tuple[Database, int],
) -> None:
    db, account_id = outbox_db
    old = NOW - timedelta(days=40)

    pending = await _enqueue(account_id)
    old_acked = await _enqueue(account_id, now=old, expires_at=old + timedelta(seconds=60))
    old_dead = await _enqueue(account_id, now=old, expires_at=old + timedelta(seconds=60))
    recent_rejected = await _enqueue(account_id)

    await outbox.claim(lease_owner="dispatcher", now=old)
    await outbox.mark_published(old_acked.outbox_id, now=old)
    await outbox.mark_ack(old_acked.outbox_id, now=old)
    await outbox.mark_dead(old_dead.outbox_id, result_code="POISON", now=old)
    await outbox.claim(lease_owner="dispatcher", now=NOW)
    await outbox.mark_published(recent_rejected.outbox_id, now=NOW)
    await outbox.mark_reject(recent_rejected.outbox_id, result_code="R10", now=NOW)

    deleted = await outbox.purge_terminal(retention_days=30, now=NOW)

    assert deleted == 2
    async with db.session() as session:
        remaining = set(
            (
                await session.execute(select(OrderOutbox.outbox_id))
            )
            .scalars()
            .all()
        )
    assert remaining == {pending.outbox_id, recent_rejected.outbox_id}


async def test_requeue_only_allows_dead_and_expired_requires_force(
    outbox_db: tuple[Database, int],
) -> None:
    db, account_id = outbox_db
    dead = await _enqueue(account_id)
    expired_dead = await _enqueue(account_id, expires_at=NOW - timedelta(seconds=1))
    acked = await _enqueue(account_id)

    await outbox.mark_dead(dead.outbox_id, result_code="POISON", now=NOW)
    await outbox.mark_dead(expired_dead.outbox_id, result_code="POISON", now=NOW)
    await outbox.claim(lease_owner="dispatcher", now=NOW)
    await outbox.mark_published(acked.outbox_id, now=NOW)
    await outbox.mark_ack(acked.outbox_id, now=NOW)

    assert await outbox.requeue(dead.outbox_id, now=NOW) is True
    requeued = await _load(db, dead.outbox_id)
    assert requeued.status == outbox.STATUS_PENDING
    assert requeued.attempt_count == 0
    assert requeued.terminal_at is None
    assert requeued.result_code is None

    assert await outbox.requeue(expired_dead.outbox_id, now=NOW) is False
    assert await outbox.requeue(expired_dead.outbox_id, force=True, now=NOW) is True
    replayed = await _load(db, expired_dead.outbox_id)
    assert replayed.status == outbox.STATUS_PENDING
    # force 重放必须重开有效期，否则 claim 前的 expire_due 会立即再次过期。
    assert replayed.expires_at > NOW
    assert await outbox.requeue(acked.outbox_id, now=NOW) is False

    # 账号删除后的 NULL 行不自动复活（设计 §6.4）。
    async with db.session() as session:
        await session.execute(
            update(OrderOutbox)
            .where(OrderOutbox.outbox_id == expired_dead.outbox_id)
            .values(status=outbox.STATUS_DEAD, account_id=None, result_code="ACCOUNT_DELETED")
        )
    assert await outbox.requeue(expired_dead.outbox_id, force=True, now=NOW) is False


async def test_requeue_force_expiry_can_be_claimed_next_round(
    outbox_db: tuple[Database, int],
) -> None:
    """force 重放已过期行后，claim 的第一件事 expire_due 不得再把它置 EXPIRED。"""
    db, account_id = outbox_db
    row = await _enqueue(account_id, expires_at=NOW - timedelta(seconds=10))
    await outbox.mark_dead(row.outbox_id, result_code="POISON", now=NOW)

    assert await outbox.requeue(row.outbox_id, force=True, now=NOW) is True
    claimed = await outbox.claim(lease_owner="dispatcher", now=NOW)

    assert [item.outbox_id for item in claimed] == [row.outbox_id]
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_CLAIMED


async def test_requeue_accepts_explicit_expiry_and_rejects_past_value(
    outbox_db: tuple[Database, int],
) -> None:
    db, account_id = outbox_db
    row = await _enqueue(account_id, expires_at=NOW - timedelta(seconds=10))
    await outbox.mark_dead(row.outbox_id, result_code="POISON", now=NOW)

    explicit = NOW + timedelta(seconds=120)
    assert (
        await outbox.requeue(
            row.outbox_id, force=True, expires_at=explicit, now=NOW
        )
        is True
    )
    assert (await _load(db, row.outbox_id)).expires_at == explicit

    another = await _enqueue(account_id, expires_at=NOW - timedelta(seconds=10))
    await outbox.mark_dead(another.outbox_id, result_code="POISON", now=NOW)
    with pytest.raises(ValueError, match="expires_at"):
        await outbox.requeue(
            another.outbox_id, force=True, expires_at=NOW - timedelta(seconds=1), now=NOW
        )


async def test_enqueue_rejects_payload_row_field_conflicts(
    outbox_db: tuple[Database, int],
) -> None:
    """payload 中与行参数不同源的业务字段必须 fail-closed，不得静默覆盖。"""
    _, account_id = outbox_db
    for field, value in (
        ("outbox_id", "other-outbox"),
        ("idempotency_key", "other-idem"),
        ("instance_id", "other-instance"),
        ("contract", "rb2702"),
        ("symbol", "hc"),
        ("direction", "SHORT"),
        ("offset", "CLOSE"),
        ("quantity", "2"),
        ("signal_id", "other-signal"),
        ("source", "STRATEGY"),
    ):
        kwargs = _enqueue_kwargs(account_id)
        kwargs["payload"] = {**kwargs["payload"], field: value}
        with pytest.raises(ValueError, match=field):
            await outbox.enqueue(**kwargs)

    # account_id 在 payload 中单独校验（数值不同源即 fail-closed）。
    kwargs = _enqueue_kwargs(account_id)
    kwargs["payload"] = {**kwargs["payload"], "account_id": account_id + 1}
    with pytest.raises(ValueError, match="account_id"):
        await outbox.enqueue(**kwargs)


async def test_enqueue_accepts_equivalent_decimal_payload_fields(
    outbox_db: tuple[Database, int],
) -> None:
    """相同数值的不同文本形式不是冲突（Decimal 归一化）。"""
    db, account_id = outbox_db
    row = await _enqueue(
        account_id,
        payload={"price_type": "LIMIT", "limit_price": "3500.0", "quantity": "1.00"},
    )
    stored = await _load(db, row.outbox_id)
    assert stored.quantity == Decimal("1")
    assert stored.payload["quantity"] == "1"


def test_request_fingerprint_normalizes_decimal_equivalents() -> None:
    base = {
        "account_id": 1,
        "contract": "rb2701",
        "direction": "LONG",
        "offset": "OPEN",
        "quantity": "1",
        "price_type": "LIMIT",
        "limit_price": "3500.0",
        "trail_distance": "2",
    }
    equivalent = {
        **base,
        "quantity": Decimal("1.00"),
        "limit_price": Decimal("3500"),
        "trail_distance": Decimal("2.0"),
    }
    assert outbox.request_fingerprint(base) == outbox.request_fingerprint(equivalent)
    assert outbox.normalize_request_payload(equivalent)["limit_price"] == "3500"

    changed = {**base, "quantity": "2"}
    assert outbox.request_fingerprint(base) != outbox.request_fingerprint(changed)
