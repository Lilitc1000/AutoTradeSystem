"""trade_gateway 真实柜台拒单回执与 BROKER_REJECTED 风险/审计（真实 PG）。

覆盖：
- 真实柜台拒单（有 order_ref，或明确 CTP 拒单原因）落库后发布一次
  ``trade.order.status``（全局 + ``.acct.<account_id>``）并写风险/审计；
- account_id 从 DB 订单行补齐（原始记录可不带 account_id）；
- 同一 order_id 重复记录只通知一次；
- 本地 reservation/guard 拒绝（无 order_ref、idempotency_reservation*）不发布；
- 风险/审计落库失败只告警，不阻断状态发布；
- 晚到拒单不得覆盖已 FILLED 的订单，也不误发拒单回执；
- 策略单同样写事件（instance_id/signal_id 原样保留，前端按 instance 过滤）。
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from futures_trading.processes import trade_gateway_events as events_module
from futures_trading.processes.trade_gateway import TradeGateway
from futures_trading.trading.application.execution import order_projection as order_projection_module
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    Order,
    RiskEvent,
    TradeAccount,
)

pytestmark = pytest.mark.db

_REASON = "CTP 拒单（柜台未提供原因；OrderStatus=5，OrderSubmitStatus=4）"
_ACCOUNT_CHANNEL = "trade.order.status.acct.{}"


class RecordingBus:
    """只记录发布；全局/账号作用域由 publish_status 双写。"""

    def __init__(self) -> None:
        self.published: list[tuple[str, dict[str, Any]]] = []

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        self.published.append((channel, payload))


@pytest.fixture
async def reject_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> tuple[Database, int]:
    monkeypatch.setattr(order_projection_module, "database", db)
    monkeypatch.setattr(events_module, "database", db)
    async with db.session() as session:
        account = TradeAccount(
            name=f"broker-reject-{uuid.uuid4().hex[:8]}",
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
    return db, account_id


def _gateway(bus: RecordingBus) -> TradeGateway:
    gateway = TradeGateway([], dry_run=True)
    gateway._bus = bus
    return gateway


def _record(
    account_id: int | None,
    *,
    order_id: str,
    status: str = "REJECTED",
    reject_reason: str | None = _REASON,
    order_ref: str | None = "101",
    instance_id: str = "manual",
    signal_id: str | None = "manual-signal",
    contract: str = "ag2702",
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "order_id": order_id,
        "idempotency_key": f"idem-{order_id}",
        "instance_id": instance_id,
        "signal_id": signal_id,
        "contract": contract,
        "symbol": "".join(ch for ch in contract if not ch.isdigit()),
        "direction": "LONG",
        "offset": "OPEN",
        "quantity": "1",
        "price_type": "LIMIT",
        "limit_price": "1000",
        "status": status,
        "filled_quantity": "0",
        "reject_reason": reject_reason,
        "order_ref": order_ref,
    }
    if account_id is not None:
        record["account_id"] = account_id
    return record


async def _seed_order(
    account_id: int,
    order_id: str,
    *,
    instance_id: str = "manual",
    signal_id: str | None = "manual-signal",
) -> None:
    """模拟提交前占位/已提交行：带 account_id，尚无 order_ref、状态 PENDING。"""
    await order_projection_module.persist_order_record(
        _record(
            account_id,
            order_id=order_id,
            status="PENDING",
            reject_reason=None,
            order_ref=None,
            instance_id=instance_id,
            signal_id=signal_id,
        )
    )


async def _order(db: Database, order_id: str) -> Order:
    async with db.session() as session:
        return (await session.execute(select(Order).where(Order.order_id == order_id))).scalar_one()


async def _risk_events(db: Database) -> list[RiskEvent]:
    async with db.session() as session:
        rows = (await session.execute(select(RiskEvent).where(RiskEvent.rule == "BROKER_REJECTED"))).scalars().all()
    return list(rows)


async def _audit_logs(db: Database) -> list[AuditLog]:
    async with db.session() as session:
        rows = (
            (await session.execute(select(AuditLog).where(AuditLog.action == "order.broker_rejected"))).scalars().all()
        )
    return list(rows)


async def test_broker_reject_publishes_account_scoped_status_and_events(
    reject_db: tuple[Database, int],
) -> None:
    db, account_id = reject_db
    order_id = f"manual-{uuid.uuid4().hex[:16]}"
    signal_id = f"manual-{uuid.uuid4().hex[:12]}"
    await _seed_order(account_id, order_id, signal_id=signal_id)
    bus = RecordingBus()
    gateway = _gateway(bus)

    # 记录本身不带 account_id：必须从 DB 订单行补齐才能发到账号作用域频道。
    await gateway._process_order_record(
        _record(
            None,
            order_id=order_id,
            reject_reason=_REASON,
            order_ref="101",
            signal_id=signal_id,
        )
    )

    assert [channel for channel, _ in bus.published] == [
        "trade.order.status",
        _ACCOUNT_CHANNEL.format(account_id),
    ]
    global_payload = bus.published[0][1]
    assert bus.published[1][1] == global_payload
    assert global_payload["status"] == "REJECTED"
    assert global_payload["error_code"] == "BROKER_REJECTED"
    assert global_payload["code"] == "BROKER_REJECTED"
    assert global_payload["result_code"] == "BROKER_REJECTED"
    assert global_payload["instance_id"] == "manual"
    assert global_payload["signal_id"] == signal_id
    assert global_payload["account_id"] == account_id
    assert global_payload["contract"] == "ag2702"
    assert global_payload["order_id"] == order_id
    assert global_payload["reject_reason"] == _REASON
    assert _REASON in global_payload["msg"]
    assert "重新下单" in global_payload["msg"]
    assert global_payload["error"] == global_payload["msg"]

    row = await _order(db, order_id)
    assert row.status == "REJECTED"
    assert row.account_id == account_id
    assert row.order_ref == "101"
    assert row.reject_reason == _REASON

    risks = await _risk_events(db)
    assert len(risks) == 1
    risk = risks[0]
    assert risk.severity == "HIGH"
    assert risk.instance_id == "manual"
    assert risk.detail["account_id"] == account_id
    assert risk.detail["order_id"] == order_id
    assert risk.detail["signal_id"] == signal_id
    assert risk.detail["contract"] == "ag2702"
    assert risk.detail["reject_reason"] == _REASON
    assert risk.detail["order_ref"] == "101"

    audits = await _audit_logs(db)
    assert len(audits) == 1
    assert audits[0].actor == "trade_gateway"
    assert audits[0].detail == risk.detail


async def test_duplicate_reject_record_notifies_only_once(reject_db: tuple[Database, int]) -> None:
    db, account_id = reject_db
    order_id = f"manual-{uuid.uuid4().hex[:16]}"
    await _seed_order(account_id, order_id)
    bus = RecordingBus()
    gateway = _gateway(bus)
    reject = _record(None, order_id=order_id, reject_reason=_REASON, order_ref="102")

    await gateway._process_order_record(reject)
    await gateway._process_order_record(reject)
    # 迟到的真实 ErrorMsg 更新同 order_id 的原因：仍不得重复提示/重复落事件。
    await gateway._process_order_record(
        _record(None, order_id=order_id, reject_reason="CTP 报单错误 31: 资金不足", order_ref="102")
    )

    assert len(bus.published) == 2
    assert len(await _risk_events(db)) == 1
    assert len(await _audit_logs(db)) == 1


async def test_local_reservation_reject_not_published(reject_db: tuple[Database, int]) -> None:
    db, account_id = reject_db
    order_id = f"manual-{uuid.uuid4().hex[:16]}"
    await _seed_order(account_id, order_id)
    bus = RecordingBus()
    gateway = _gateway(bus)
    local_reason = "idempotency_reservation_failed:TRADE_GUARD_BLOCKED"

    await gateway._process_order_record(_record(None, order_id=order_id, reject_reason=local_reason, order_ref=None))

    row = await _order(db, order_id)
    assert row.status == "REJECTED"
    assert row.reject_reason == local_reason
    assert row.order_ref is None
    assert bus.published == []
    assert await _risk_events(db) == []
    assert await _audit_logs(db) == []


async def test_ctp_reason_without_order_ref_still_publishes(reject_db: tuple[Database, int]) -> None:
    db, account_id = reject_db
    order_id = f"manual-{uuid.uuid4().hex[:16]}"
    await _seed_order(account_id, order_id)
    bus = RecordingBus()
    gateway = _gateway(bus)

    await gateway._process_order_record(_record(None, order_id=order_id, reject_reason=_REASON, order_ref=None))

    assert [channel for channel, _ in bus.published] == [
        "trade.order.status",
        _ACCOUNT_CHANNEL.format(account_id),
    ]
    assert bus.published[0][1]["reject_reason"] == _REASON
    assert len(await _risk_events(db)) == 1
    assert len(await _audit_logs(db)) == 1


async def test_broker_reject_without_reason_uses_fallback_message(
    reject_db: tuple[Database, int],
) -> None:
    db, account_id = reject_db
    order_id = f"manual-{uuid.uuid4().hex[:16]}"
    await _seed_order(account_id, order_id)
    bus = RecordingBus()
    gateway = _gateway(bus)

    await gateway._process_order_record(_record(None, order_id=order_id, reject_reason=None, order_ref="103"))

    payload = bus.published[0][1]
    assert payload["msg"] == "柜台拒绝报单：柜台未提供原因；请核对限价/交易时段/资金/持仓后重新下单"
    assert payload["reject_reason"] is None
    risks = await _risk_events(db)
    assert len(risks) == 1
    assert risks[0].detail["reject_reason"] is None


async def test_risk_audit_persist_failure_still_publishes(
    reject_db: tuple[Database, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, account_id = reject_db
    order_id = f"manual-{uuid.uuid4().hex[:16]}"
    await _seed_order(account_id, order_id)
    bus = RecordingBus()
    gateway = _gateway(bus)

    async def _fail(_row: Order, _detail: dict[str, Any]) -> None:
        raise RuntimeError("risk_events/audit_log insert failed")

    monkeypatch.setattr(gateway, "_persist_broker_reject_events", _fail)

    await gateway._process_order_record(_record(None, order_id=order_id, reject_reason=_REASON, order_ref="104"))

    assert [channel for channel, _ in bus.published] == [
        "trade.order.status",
        _ACCOUNT_CHANNEL.format(account_id),
    ]
    payload = bus.published[0][1]
    assert payload["status"] == "REJECTED"
    assert payload["error_code"] == "BROKER_REJECTED"
    assert payload["order_id"] == order_id
    assert await _risk_events(db) == []
    assert await _audit_logs(db) == []
    assert order_id in gateway._broker_reject_notified


async def test_late_reject_after_filled_does_not_publish(reject_db: tuple[Database, int]) -> None:
    db, account_id = reject_db
    order_id = f"manual-{uuid.uuid4().hex[:16]}"
    await order_projection_module.persist_order_record(
        _record(
            account_id,
            order_id=order_id,
            status="FILLED",
            reject_reason=None,
            order_ref="105",
        )
    )
    bus = RecordingBus()
    gateway = _gateway(bus)

    await gateway._process_order_record(_record(None, order_id=order_id, reject_reason=_REASON, order_ref="105"))

    row = await _order(db, order_id)
    assert row.status == "FILLED"
    assert bus.published == []
    assert await _risk_events(db) == []
    assert await _audit_logs(db) == []


async def test_strategy_reject_records_event_with_instance(reject_db: tuple[Database, int]) -> None:
    db, account_id = reject_db
    order_id = f"strat-{uuid.uuid4().hex[:16]}"
    await _seed_order(account_id, order_id, instance_id="strat-live-1", signal_id="sig-123")
    bus = RecordingBus()
    gateway = _gateway(bus)

    await gateway._process_order_record(
        _record(
            None,
            order_id=order_id,
            reject_reason=_REASON,
            order_ref="106",
            instance_id="strat-live-1",
            signal_id="sig-123",
        )
    )

    assert [channel for channel, _ in bus.published] == [
        "trade.order.status",
        _ACCOUNT_CHANNEL.format(account_id),
    ]
    payload = bus.published[0][1]
    assert payload["instance_id"] == "strat-live-1"
    assert payload["signal_id"] == "sig-123"
    assert payload["account_id"] == account_id
    risks = await _risk_events(db)
    assert len(risks) == 1
    assert risks[0].instance_id == "strat-live-1"
    assert risks[0].detail["signal_id"] == "sig-123"
    assert len(await _audit_logs(db)) == 1


async def test_long_or_control_broker_reason_is_sanitized_before_publish_and_events(
    reject_db: tuple[Database, int],
) -> None:
    db, account_id = reject_db
    order_id = f"manual-{uuid.uuid4().hex[:16]}"
    await _seed_order(account_id, order_id)
    bus = RecordingBus()
    gateway = _gateway(bus)
    raw_reason = "CTP 报单错误 31: 资金不足\n\t" + "x" * 500 + "\x07"

    await gateway._process_order_record(_record(None, order_id=order_id, reject_reason=raw_reason, order_ref="107"))

    payload = bus.published[0][1]
    assert "\n" not in payload["reject_reason"] and "\t" not in payload["reject_reason"]
    assert "\x07" not in payload["reject_reason"]
    assert len(payload["reject_reason"]) == 300
    assert payload["reject_reason"].endswith("…")
    assert "\n" not in payload["msg"] and "\x07" not in payload["msg"]
    risks = await _risk_events(db)
    audits = await _audit_logs(db)
    assert risks[0].detail["reject_reason"] == payload["reject_reason"]
    assert audits[0].detail["reject_reason"] == payload["reject_reason"]


async def test_cancelled_order_publishes_terminal_status_once_for_intent(
    reject_db: tuple[Database, int],
) -> None:
    """撤单终态必须带真实 order_id 发布一次，供策略 intent 收敛（无成交时）。"""
    db, account_id = reject_db
    order_id = f"si-strat-{uuid.uuid4().hex[:12]}"
    record = _record(
        account_id,
        order_id=order_id,
        status="CANCELLED",
        reject_reason=None,
        order_ref="108",
        instance_id="si-strat",
        signal_id="intent-cancel",
    )
    bus = RecordingBus()
    gateway = _gateway(bus)

    await gateway._process_order_record(record)
    await gateway._process_order_record(record)

    events = [payload for channel, payload in bus.published if channel == "trade.order.status"]
    assert len(events) == 1
    event = events[0]
    assert event["status"] == "CANCELLED"
    assert event["order_id"] == order_id
    assert event["signal_id"] == "intent-cancel"
    assert event["instance_id"] == "si-strat"
    assert event["account_id"] == account_id
    assert event["filled"] == event["filled_quantity"]
    assert Decimal(event["filled"]) == 0
    assert Decimal(event["requested"]) == 1
    assert len([p for channel, p in bus.published if channel == f"trade.order.status.acct.{account_id}"]) == 1
    assert not [p for _channel, p in bus.published if p.get("status") == "REJECTED"]
