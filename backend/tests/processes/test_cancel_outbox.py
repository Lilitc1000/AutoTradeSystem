"""O4-A：撤单 outbox 的 API 生产端与 gateway 消费端（真实 PG，假 bus/router）。

覆盖设计页 §23.4/§23.5 / WO4A-05~07 与 O4-D 硬切：
- API 撤单永远走 outbox：audit + CANCEL outbox 同事务，不 direct publish；
- 重复在途撤单返回既有行（duplicate），不新增行；
- 入队失败 → 503 且审计/行全回滚、无 publish；
- gateway：ACKED(CANCEL_REQUESTED/ALREADY_TERMINAL)、REJECTED(目标/三件套/
  过期/账号)、router 异常保持非终态。
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import select, update

from futures_trading.processes import trade_gateway as tg
from futures_trading.trading.application import account_service as account_service_module
from futures_trading.trading.application import order_outbox as outbox
from futures_trading.trading.application import (
    outbox_cancel_execution,
    outbox_consumer_support,
    outbox_order_execution,
    strategy_catalog,
    strategy_instance_batch,
    strategy_instance_lifecycle,
    strategy_instance_query,
    strategy_instance_service,
    strategy_runtime_observation,
    strategy_state_payload,
    strategy_state_service,
    strategy_version_service,
)
from futures_trading.trading.application import (
    outbox_consume_status as outbox_consume_status_module,
)
from futures_trading.trading.application.order_outbox_consumer import consume_cancels
from futures_trading.trading.application.outbox_consumer_support import (
    CANCEL_CHANNEL,
    STATUS_CHANNEL,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    Order,
    OrderOutbox,
    TradeAccount,
    WebUser,
)
from futures_trading.trading.router import orders as orders_module
from futures_trading.trading.router import trading_shared

pytestmark = pytest.mark.db

NOW = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)


class _FakeConsumeBus:
    def __init__(self, messages: list[tuple[str, dict[str, Any]]] | None = None) -> None:
        self._messages = messages or []
        self.published: list[tuple[str, dict[str, Any]]] = []

    async def subscribe(self, *channels: str):  # noqa: ARG002 - 对齐真 bus 签名
        for channel, payload in self._messages:
            yield channel, payload
        await asyncio.sleep(0)

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        self.published.append((channel, payload))


class _FakeCancelRouter:
    def __init__(
        self,
        *,
        result: dict[str, Any] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.calls: list[tuple[str, int | None, str, str | None]] = []
        self._result = result
        self._error = error

    async def cancel(
        self,
        order_id: str,
        account_id: int | None,
        *,
        actor: str = "",
        reason: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append((order_id, account_id, actor, reason))
        if self._error is not None:
            raise self._error
        if self._result is not None:
            return self._result
        return {
            "status": "CANCEL_REQUESTED",
            "already_terminal": False,
            "order_id": order_id,
            "account_id": account_id,
            "order_ref": "101",
            "front_id": 1,
            "session_id": 2,
        }


@pytest.fixture
async def cancel_outbox_env(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> tuple[Database, WebUser, int]:
    monkeypatch.setattr(trading_shared, "database", db)
    monkeypatch.setattr(account_service_module, "database", db)
    monkeypatch.setattr(strategy_catalog, "database", db)
    monkeypatch.setattr(strategy_instance_batch, "database", db)
    monkeypatch.setattr(strategy_instance_query, "database", db)
    monkeypatch.setattr(strategy_instance_lifecycle, "database", db)
    monkeypatch.setattr(strategy_instance_service, "database", db)
    monkeypatch.setattr(strategy_runtime_observation, "database", db)
    monkeypatch.setattr(strategy_state_payload, "database", db)
    monkeypatch.setattr(strategy_state_service, "database", db)
    monkeypatch.setattr(strategy_version_service, "database", db)
    monkeypatch.setattr(outbox, "database", db)
    monkeypatch.setattr(tg, "database", db)
    for module in (
        outbox_consume_status_module,
        outbox_order_execution,
        outbox_cancel_execution,
        outbox_consumer_support,
    ):
        monkeypatch.setattr(module, "database", db)
    async with db.session() as session:
        user = WebUser(username="cancel-outbox-user", password_hash="x", role="user")
        session.add(user)
        await session.flush()
        account = TradeAccount(
            owner_id=int(user.id),
            name="cancel-outbox-account",
            broker_id="9999",
            user_id=f"cancel-outbox-{uuid.uuid4().hex[:8]}",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://a",
            trade_front="tcp://a",
            is_active=True,
        )
        session.add(account)
        await session.flush()
        account_id = int(account.id)
        session.add(
            Order(
                order_id="o-cancel-api",
                idempotency_key="idem-cancel-api",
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
    return db, user, account_id


async def _outbox_rows(db: Database) -> list[OrderOutbox]:
    async with db.session() as session:
        return list(
            (
                await session.execute(select(OrderOutbox).order_by(OrderOutbox.id))
            )
            .scalars()
            .all()
        )


async def _audits(db: Database) -> list[AuditLog]:
    async with db.session() as session:
        return list(
            (
                await session.execute(
                    select(AuditLog).where(
                        AuditLog.action == "order.cancel.request"
                    )
                )
            )
            .scalars()
            .all()
        )


async def _enqueue_cancel_row(
    db: Database, account_id: int, *, actor: str = "alice"
) -> OrderOutbox:
    async with db.session() as session:
        row, _ = await outbox.enqueue_cancel(
            session,
            outbox_id=f"ob-{uuid.uuid4().hex}",
            target_order_id="o-cancel-api",
            account_id=account_id,
            actor=actor,
            reason="unit",
            now=datetime.now(UTC),
        )
        return row


async def _load_row(db: Database, outbox_id: str) -> OrderOutbox:
    async with db.session() as session:
        return (
            await session.execute(
                select(OrderOutbox).where(OrderOutbox.outbox_id == outbox_id)
            )
        ).scalar_one()


# ------------------------------------------------------------------ API


async def test_api_cancel_enqueues_outbox_without_publish(
    cancel_outbox_env: tuple[Database, WebUser, int],
) -> None:
    db, user, account_id = cancel_outbox_env

    result = await orders_module.cancel_order(
        "o-cancel-api", user, orders_module.CancelOrderIn(reason="risk off")
    )

    assert result["accepted"] is True
    assert result["queued"] is True
    assert result["state"] == "QUEUED"
    assert result["duplicate"] is False
    assert result["account_id"] == account_id
    rows = await _outbox_rows(db)
    assert len(rows) == 1
    assert rows[0].outbox_id == result["outbox_ids"][0]
    assert rows[0].command_type == "CANCEL"
    assert rows[0].target_order_id == "o-cancel-api"
    assert rows[0].status == outbox.STATUS_PENDING
    audits = await _audits(db)
    assert len(audits) == 1
    assert audits[0].detail["result"] == "requested"
    assert audits[0].detail["outbox_id"] == rows[0].outbox_id


async def test_api_cancel_duplicate_inflight_returns_existing_row(
    cancel_outbox_env: tuple[Database, WebUser, int],
) -> None:
    db, user, account_id = cancel_outbox_env

    first = await orders_module.cancel_order("o-cancel-api", user, None)
    second = await orders_module.cancel_order("o-cancel-api", user, None)

    assert first["duplicate"] is False
    assert second["duplicate"] is True
    assert second["outbox_ids"] == first["outbox_ids"]
    assert len(await _outbox_rows(db)) == 1
    audits = await _audits(db)
    assert [item.detail["result"] for item in audits] == ["requested", "deduplicated"]


async def test_api_cancel_terminal_order_is_409_without_outbox(
    cancel_outbox_env: tuple[Database, WebUser, int],
) -> None:
    db, user, account_id = cancel_outbox_env
    async with db.session() as session:
        await session.execute(
            update(Order).where(Order.order_id == "o-cancel-api").values(status="FILLED")
        )

    with pytest.raises(HTTPException) as exc:
        await orders_module.cancel_order("o-cancel-api", user, None)

    assert exc.value.status_code == 409
    assert await _outbox_rows(db) == []


async def test_api_cancel_outbox_failure_returns_503_and_rolls_back_audit(
    cancel_outbox_env: tuple[Database, WebUser, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, user, account_id = cancel_outbox_env

    async def _fail(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("outbox down")

    monkeypatch.setattr(orders_module, "enqueue_cancel", _fail)
    with pytest.raises(HTTPException) as exc:
        await orders_module.cancel_order("o-cancel-api", user, None)

    assert exc.value.status_code == 503
    assert await _outbox_rows(db) == []
    assert await _audits(db) == []  # 同事务回滚，无“已审计但未入队”


# ------------------------------------------------------------------ gateway


def _message(row: OrderOutbox) -> dict[str, Any]:
    return dict(row.payload)


async def test_gateway_cancel_outbox_acked_on_router_return(
    cancel_outbox_env: tuple[Database, WebUser, int],
) -> None:
    db, _user, account_id = cancel_outbox_env
    row = await _enqueue_cancel_row(db, account_id)
    router = _FakeCancelRouter()
    bus = _FakeConsumeBus([(CANCEL_CHANNEL, _message(row))])

    await consume_cancels(router, bus, tg.logger)

    assert router.calls == [("o-cancel-api", account_id, "alice", "unit")]
    stored = await _load_row(db, row.outbox_id)
    assert stored.status == outbox.STATUS_ACKED
    assert stored.result_code == "CANCEL_REQUESTED"
    statuses = [
        payload for channel, payload in bus.published if channel == STATUS_CHANNEL
    ]
    assert statuses[0]["outbox_id"] == row.outbox_id
    assert statuses[0]["status"] == "CANCEL_REQUESTED"
    # 回执 outbox_status 是 outbox 行状态，不是业务回执状态。
    assert statuses[0]["outbox_status"] == "ACKED"


async def test_gateway_cancel_outbox_already_terminal_from_router(
    cancel_outbox_env: tuple[Database, WebUser, int],
) -> None:
    db, _user, account_id = cancel_outbox_env
    row = await _enqueue_cancel_row(db, account_id)
    router = _FakeCancelRouter(
        result={
            "status": "CANCELLED",
            "already_terminal": True,
            "order_id": "o-cancel-api",
            "account_id": account_id,
        }
    )
    bus = _FakeConsumeBus([(CANCEL_CHANNEL, _message(row))])

    await consume_cancels(router, bus, tg.logger)

    stored = await _load_row(db, row.outbox_id)
    assert stored.status == outbox.STATUS_ACKED
    assert stored.result_code == "ALREADY_TERMINAL"


async def test_gateway_cancel_outbox_target_terminal_skips_router(
    cancel_outbox_env: tuple[Database, WebUser, int],
) -> None:
    db, _user, account_id = cancel_outbox_env
    row = await _enqueue_cancel_row(db, account_id)
    async with db.session() as session:
        await session.execute(
            update(Order).where(Order.order_id == "o-cancel-api").values(status="FILLED")
        )
    router = _FakeCancelRouter()
    bus = _FakeConsumeBus([(CANCEL_CHANNEL, _message(row))])

    await consume_cancels(router, bus, tg.logger)

    assert router.calls == []
    stored = await _load_row(db, row.outbox_id)
    assert stored.status == outbox.STATUS_ACKED
    assert stored.result_code == "ALREADY_TERMINAL"
    statuses = [
        payload for channel, payload in bus.published if channel == STATUS_CHANNEL
    ]
    assert statuses[0]["outbox_status"] == "ACKED"
    assert statuses[0]["status"] == "FILLED"


async def test_gateway_cancel_outbox_triple_missing_rejected(
    cancel_outbox_env: tuple[Database, WebUser, int],
) -> None:
    db, _user, account_id = cancel_outbox_env
    row = await _enqueue_cancel_row(db, account_id)
    async with db.session() as session:
        await session.execute(
            update(Order)
            .where(Order.order_id == "o-cancel-api")
            .values(order_ref=None)
        )
    router = _FakeCancelRouter()
    bus = _FakeConsumeBus([(CANCEL_CHANNEL, _message(row))])

    await consume_cancels(router, bus, tg.logger)

    assert router.calls == []
    stored = await _load_row(db, row.outbox_id)
    assert stored.status == outbox.STATUS_REJECTED
    assert stored.result_code == "CANCEL_TRIPLE_MISSING"
    statuses = [
        payload for channel, payload in bus.published if channel == STATUS_CHANNEL
    ]
    assert statuses[0]["outbox_status"] == "REJECTED"
    assert statuses[0]["status"] == "REJECTED"


async def test_gateway_cancel_outbox_target_missing_rejected(
    cancel_outbox_env: tuple[Database, WebUser, int],
) -> None:
    db, _user, account_id = cancel_outbox_env
    row = await _enqueue_cancel_row(db, account_id)
    async with db.session() as session:
        await session.execute(
            update(Order).where(Order.order_id == "o-cancel-api").values(
                order_id="o-renamed"
            )
        )
    router = _FakeCancelRouter()
    bus = _FakeConsumeBus([(CANCEL_CHANNEL, _message(row))])

    await consume_cancels(router, bus, tg.logger)

    assert router.calls == []
    stored = await _load_row(db, row.outbox_id)
    assert stored.status == outbox.STATUS_REJECTED
    assert stored.result_code == "CANCEL_TARGET_INVALID"


async def test_gateway_cancel_outbox_expired_rejected(
    cancel_outbox_env: tuple[Database, WebUser, int],
) -> None:
    db, _user, account_id = cancel_outbox_env
    row = await _enqueue_cancel_row(db, account_id)
    async with db.session() as session:
        await session.execute(
            update(OrderOutbox)
            .where(OrderOutbox.outbox_id == row.outbox_id)
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
    router = _FakeCancelRouter()
    bus = _FakeConsumeBus([(CANCEL_CHANNEL, _message(row))])

    await consume_cancels(router, bus, tg.logger)

    assert router.calls == []
    stored = await _load_row(db, row.outbox_id)
    assert stored.status == outbox.STATUS_REJECTED
    assert stored.result_code == "ORDER_EXPIRED"


async def test_gateway_cancel_outbox_account_mismatch_rejected(
    cancel_outbox_env: tuple[Database, WebUser, int],
) -> None:
    db, _user, account_id = cancel_outbox_env
    row = await _enqueue_cancel_row(db, account_id)
    message = {**_message(row), "account_id": account_id + 100}
    router = _FakeCancelRouter()
    bus = _FakeConsumeBus([(CANCEL_CHANNEL, message)])

    await consume_cancels(router, bus, tg.logger)

    assert router.calls == []
    stored = await _load_row(db, row.outbox_id)
    assert stored.status == outbox.STATUS_REJECTED
    assert stored.result_code == "ACCOUNT_MISMATCH"


async def test_gateway_cancel_outbox_router_error_stays_active(
    cancel_outbox_env: tuple[Database, WebUser, int],
) -> None:
    db, _user, account_id = cancel_outbox_env
    row = await _enqueue_cancel_row(db, account_id)
    async with db.session() as session:
        await session.execute(
            update(OrderOutbox)
            .where(OrderOutbox.outbox_id == row.outbox_id)
            .values(status=outbox.STATUS_PUBLISHED)
        )
    router = _FakeCancelRouter(error=RuntimeError("会话未就绪"))
    bus = _FakeConsumeBus([(CANCEL_CHANNEL, _message(row))])

    await consume_cancels(router, bus, tg.logger)

    stored = await _load_row(db, row.outbox_id)
    # 暂态：不写终态，保持 PUBLISHED 等 dispatcher 重发。
    assert stored.status == outbox.STATUS_PUBLISHED
    assert stored.result_code is None
    statuses = [
        payload for channel, payload in bus.published if channel == STATUS_CHANNEL
    ]
    assert statuses == []


async def test_gateway_cancel_outbox_terminal_row_only_replays(
    cancel_outbox_env: tuple[Database, WebUser, int],
) -> None:
    db, _user, account_id = cancel_outbox_env
    row = await _enqueue_cancel_row(db, account_id)
    assert await outbox.mark_ack(row.outbox_id, result_code="CANCEL_REQUESTED")
    router = _FakeCancelRouter()
    bus = _FakeConsumeBus([(CANCEL_CHANNEL, _message(row))])

    await consume_cancels(router, bus, tg.logger)

    assert router.calls == []
    stored = await _load_row(db, row.outbox_id)
    assert stored.status == outbox.STATUS_ACKED
    statuses = [
        payload for channel, payload in bus.published if channel == STATUS_CHANNEL
    ]
    assert statuses[0]["replay"] is True
    # 字段分离：outbox_status 是行状态（ACKED），status 是业务回执，
    # 绝不能把 ACKED 当业务 status 回放给前端。
    assert statuses[0]["outbox_status"] == "ACKED"
    assert statuses[0]["status"] == "CANCEL_REQUESTED"
    assert statuses[0]["status"] != statuses[0]["outbox_status"]


async def test_gateway_cancel_outbox_terminal_replay_falls_back_to_replayed(
    cancel_outbox_env: tuple[Database, WebUser, int],
) -> None:
    """终态行缺 result_code 时，回执 status 用 REPLAYED，不回放行状态。"""
    db, _user, account_id = cancel_outbox_env
    row = await _enqueue_cancel_row(db, account_id)
    async with db.session() as session:
        await session.execute(
            update(OrderOutbox)
            .where(OrderOutbox.outbox_id == row.outbox_id)
            .values(status=outbox.STATUS_ACKED, result_code=None)
        )
    router = _FakeCancelRouter()
    bus = _FakeConsumeBus([(CANCEL_CHANNEL, _message(row))])

    await consume_cancels(router, bus, tg.logger)

    assert router.calls == []
    statuses = [
        payload for channel, payload in bus.published if channel == STATUS_CHANNEL
    ]
    assert statuses[0]["replay"] is True
    assert statuses[0]["outbox_status"] == "ACKED"
    assert statuses[0]["status"] == "REPLAYED"


async def test_gateway_cancel_message_rejects_non_cancel_outbox_row(
    cancel_outbox_env: tuple[Database, WebUser, int],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """一般项 #2：payload 伪造成 CANCEL，但 DB 行是 ORDER → 丢弃不执行。

    若误入 ``_consume_cancel_outbox``，ORDER 行会被当作撤单置 REJECTED
    （目标订单/账号/期限全不适用），因此必须以 DB ``command_type`` 为准。
    """
    db, _user, account_id = cancel_outbox_env
    async with db.session() as session:
        order_row = await outbox.enqueue(
            outbox_id=str(uuid.uuid4()),
            source="STRATEGY",
            account_id=account_id,
            instance_id="i-order-row",
            idempotency_key=f"idem-order-row-{uuid.uuid4().hex}",
            contract="rb2701",
            symbol="rb",
            direction="LONG",
            offset="OPEN",
            quantity=Decimal("1"),
            payload={},
            expires_at=datetime.now(UTC) + timedelta(seconds=60),
            session=session,
        )
    assert order_row.command_type == "ORDER"
    message = {
        "outbox_id": order_row.outbox_id,
        "command_type": "CANCEL",
        "account_id": account_id,
    }
    router = _FakeCancelRouter()
    bus = _FakeConsumeBus([(CANCEL_CHANNEL, message)])

    with caplog.at_level(logging.ERROR):
        await consume_cancels(router, bus, tg.logger)

    assert "command_type 非 CANCEL" in caplog.text
    assert router.calls == []
    stored = await _load_row(db, order_row.outbox_id)
    assert stored.status == outbox.STATUS_PENDING
    assert stored.result_code is None
    assert [
        payload for channel, payload in bus.published if channel == STATUS_CHANNEL
    ] == []
