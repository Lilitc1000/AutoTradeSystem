"""O4-D 硬切：手动 OPEN 同事务写 audit + order_outbox（真实 PG）。

覆盖设计页 §9.1/§12.2/§24 与 O4-D 硬切：
- 手动 OPEN 永远走 outbox：同一事务写 audit 与 outbox，返回 queued/outbox_ids；
  producer 不持有总线通道，提交后不 direct publish；
- 入队失败全回滚 → 503，审计不落、无 outbox 行；
- producer 必须使用 enqueue 返回行的 outbox_id；
- CLOSE/CLOSE_TODAY/CLOSE_YESTERDAY 永远 409 LEGACY_CLOSE_DISABLED，
  不读快照、不写 outbox/审计；
- O4-B：`client_request_id` 重复请求返回既有行、参数不一致 409、
  不传字段回归、预查 miss 后的唯一索引并发兜底。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    OrderOutbox,
    TradeAccount,
    WebUser,
)
from futures_trading.trading.router import manual_order as manual_module

pytestmark = pytest.mark.db


def _assert_no_direct_publish_channel() -> None:
    """O4-D 硬切：手动路由不持有总线，不存在 direct publish 通道。"""
    assert not hasattr(manual_module, "MessageBus")


@pytest.fixture
async def manual_db(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> tuple[Database, int, WebUser]:
    monkeypatch.setattr(manual_module, "database", db)

    async def _allow(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(manual_module, "ensure_no_locked_position", _allow)
    async with db.session() as session:
        user = WebUser(
            username=f"manual-outbox-{uuid.uuid4().hex[:8]}",
            password_hash="x",
            role="admin",
        )
        session.add(user)
        await session.flush()
        account = TradeAccount(
            owner_id=user.id,
            name=f"manual-outbox-{uuid.uuid4().hex[:8]}",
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
    # user 需在测试库会话关闭后仍可读属性（expire_on_commit=False）
    return db, account_id, user


def _payload(account_id: int, **overrides: Any) -> manual_module.ManualOrderIn:
    values: dict[str, Any] = {
        "account_id": account_id,
        "contract": "rb2701",
        "direction": "LONG",
        "offset": "OPEN",
        "quantity": 2,
        "limit_price": Decimal("3067"),
    }
    values.update(overrides)
    return manual_module.ManualOrderIn(**values)


async def _audit_count(db: Database) -> int:
    async with db.session() as session:
        return int(
            (
                await session.execute(
                    select(func.count(AuditLog.id)).where(
                        AuditLog.action == "manual_order"
                    )
                )
            ).scalar_one()
        )


async def _outbox_rows(db: Database) -> list[OrderOutbox]:
    async with db.session() as session:
        return list((await session.execute(select(OrderOutbox))).scalars().all())


async def test_manual_open_writes_audit_and_outbox_without_direct_publish(
    manual_db: tuple[Database, int, WebUser],
) -> None:
    db, account_id, user = manual_db

    result = await manual_module.place_manual_order(_payload(account_id), user)

    assert result["accepted"] is True
    assert result["queued"] is True
    assert result["state"] == "QUEUED"
    assert result["batch_id"] is None
    assert len(result["outbox_ids"]) == 1
    assert result["note"].startswith("已入队")
    # 硬切后手动路由没有总线通道，禁止“既写 outbox 又直接 publish”双发。
    _assert_no_direct_publish_channel()

    rows = await _outbox_rows(db)
    assert len(rows) == 1
    row = rows[0]
    assert row.outbox_id == result["outbox_ids"][0]
    assert row.status == "PENDING"
    assert row.source == "MANUAL"
    assert row.instance_id == "manual"
    assert row.account_id == account_id
    assert row.signal_id == result["signal_id"]
    assert row.quantity == Decimal("2")
    assert row.payload["outbox_id"] == row.outbox_id
    assert row.payload["idempotency_key"] == row.idempotency_key
    assert row.payload["account_id"] == account_id
    assert row.payload["contract"] == "rb2701"
    assert row.expires_at > datetime.now(UTC)

    async with db.session() as session:
        audit = (await session.execute(select(AuditLog))).scalars().one()
    assert audit.action == "manual_order"
    assert audit.detail["outbox_id"] == row.outbox_id
    assert audit.detail["delivery"] == "outbox"
    assert audit.detail["signal_id"] == row.signal_id


async def test_manual_open_does_not_need_redis(
    manual_db: tuple[Database, int, WebUser],
) -> None:
    """INV-O11：Redis 不可用不影响 producer 入队（producer 不碰总线）。"""
    db, account_id, user = manual_db

    result = await manual_module.place_manual_order(_payload(account_id), user)

    assert result["queued"] is True
    assert len(await _outbox_rows(db)) == 1
    _assert_no_direct_publish_channel()


async def test_outbox_enqueue_failure_rolls_back_audit_and_returns_503(
    manual_db: tuple[Database, int, WebUser],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, account_id, user = manual_db

    async def _fail(**_kwargs: Any) -> Any:
        raise RuntimeError("outbox insert failed")

    monkeypatch.setattr(
        manual_module, "outbox_service", SimpleNamespace(enqueue=_fail)
    )

    with pytest.raises(HTTPException) as exc_info:
        await manual_module.place_manual_order(_payload(account_id), user)

    assert exc_info.value.status_code == 503
    assert "OUTBOX_UNAVAILABLE" in str(exc_info.value.detail)
    # 事务回滚：审计不得落库、outbox 不得有行；路由也无 direct publish 通道。
    assert await _audit_count(db) == 0
    assert await _outbox_rows(db) == []
    _assert_no_direct_publish_channel()


async def test_outbox_uses_id_returned_by_enqueue(
    manual_db: tuple[Database, int, WebUser],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """交接约定：返回行的 outbox_id 才是权威，禁止复用本次生成值。"""
    _db, account_id, user = manual_db

    async def _enqueue_returns_existing(**_kwargs: Any) -> Any:
        return SimpleNamespace(outbox_id="00000000-0000-0000-0000-000000000001")

    monkeypatch.setattr(
        manual_module, "outbox_service", SimpleNamespace(enqueue=_enqueue_returns_existing)
    )

    result = await manual_module.place_manual_order(_payload(account_id), user)

    assert result["outbox_ids"] == ["00000000-0000-0000-0000-000000000001"]


# ---------------------------------------------------------------------------
# O4-B：client_request_id 幂等（手动 OPEN 单腿永远生效）
# ---------------------------------------------------------------------------


async def _audits(db: Database) -> list[AuditLog]:
    async with db.session() as session:
        return list(
            (
                await session.execute(
                    select(AuditLog)
                    .where(AuditLog.action == "manual_order")
                    .order_by(AuditLog.id)
                )
            )
            .scalars()
            .all()
        )


async def test_client_request_id_duplicate_returns_same_outbox(
    manual_db: tuple[Database, int, WebUser],
) -> None:
    """同一 client_request_id + 同参数：返回既有 outbox，不新增行。"""
    db, account_id, user = manual_db
    payload = _payload(account_id, client_request_id="req-dup-1")

    first = await manual_module.place_manual_order(payload, user)
    second = await manual_module.place_manual_order(payload, user)

    assert first["duplicate"] is False
    assert second["duplicate"] is True
    assert second["outbox_ids"] == first["outbox_ids"]
    assert second["signal_id"] == first["signal_id"]
    assert second["note"] == "重复请求已合并，未重复下单"

    rows = await _outbox_rows(db)
    assert len(rows) == 1
    audits = await _audits(db)
    assert len(audits) == 2
    assert audits[0].detail.get("result") is None
    assert audits[1].detail["result"] == "deduplicated"
    assert audits[1].detail["client_request_id"] == "req-dup-1"
    assert audits[1].detail["outbox_id"] == rows[0].outbox_id


async def test_client_request_id_conflict_is_409_without_side_effects(
    manual_db: tuple[Database, int, WebUser],
) -> None:
    """同 id 不同参数：409 CLIENT_REQUEST_ID_CONFLICT，不写 audit/outbox。"""
    db, account_id, user = manual_db

    first = await manual_module.place_manual_order(
        _payload(account_id, client_request_id="req-conflict", quantity=2), user
    )
    with pytest.raises(HTTPException) as exc_info:
        await manual_module.place_manual_order(
            _payload(account_id, client_request_id="req-conflict", quantity=3), user
        )

    assert exc_info.value.status_code == 409
    detail = str(exc_info.value.detail)
    assert "CLIENT_REQUEST_ID_CONFLICT" in detail
    assert "quantity" in detail
    # 冲突请求不得新增审计/outbox。
    assert len(await _outbox_rows(db)) == 1
    assert len(await _audits(db)) == 1
    assert first["duplicate"] is False


async def test_client_request_id_absent_keeps_two_orders(
    manual_db: tuple[Database, int, WebUser],
) -> None:
    """旧客户端不传字段：行为不变（两次新 signal/两行 outbox）。"""
    db, account_id, user = manual_db

    first = await manual_module.place_manual_order(_payload(account_id), user)
    second = await manual_module.place_manual_order(_payload(account_id), user)

    assert first["duplicate"] is False
    assert second["duplicate"] is False
    assert first["signal_id"] != second["signal_id"]
    assert first["outbox_ids"] != second["outbox_ids"]
    assert len(await _outbox_rows(db)) == 2
    assert len(await _audits(db)) == 2


async def test_client_request_id_concurrent_conflict_returns_existing_row(
    manual_db: tuple[Database, int, WebUser],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """并发窗口：预查 miss 后 enqueue 唯一索引冲突 → 返回既有行（不 500）。"""
    db, account_id, user = manual_db
    payload = _payload(account_id, client_request_id="req-concurrent")

    first = await manual_module.place_manual_order(payload, user)

    # 模拟另一请求已在预查之后插入：本次预查必须 miss，但 enqueue 会撞
    # uq_order_outbox_client_request 并返回既有行。
    real_service = manual_module.outbox_service

    async def _precheck_miss(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(
        manual_module,
        "outbox_service",
        SimpleNamespace(
            get_by_client_request_id=_precheck_miss,
            enqueue=real_service.enqueue,
            request_fingerprint=real_service.request_fingerprint,
            fingerprint_diff_fields=real_service.fingerprint_diff_fields,
        ),
    )

    second = await manual_module.place_manual_order(payload, user)

    assert second["duplicate"] is True
    assert second["outbox_ids"] == first["outbox_ids"]
    assert second["signal_id"] == first["signal_id"]
    assert len(await _outbox_rows(db)) == 1
    audits = await _audits(db)
    assert len(audits) == 2
    assert audits[1].detail["result"] == "deduplicated"


async def test_close_rejected_409_without_side_effects_and_ignores_client_request_id(
    manual_db: tuple[Database, int, WebUser],
) -> None:
    """O4-D 硬切：CLOSE 永远 409，不读快照、不写 outbox/审计。"""
    db, account_id, user = manual_db
    payload = _payload(
        account_id,
        direction="SHORT",
        offset="CLOSE",
        quantity=1,
        client_request_id="req-close",
    )
    for _ in range(2):
        with pytest.raises(HTTPException) as exc_info:
            await manual_module.place_manual_order(payload, user)
        assert exc_info.value.status_code == 409
        assert "LEGACY_CLOSE_DISABLED" in str(exc_info.value.detail)
        assert "/api/trading/close-tasks" in str(exc_info.value.detail)

    assert await _outbox_rows(db) == []
    assert await _audits(db) == []
