"""柜台快照：撤单/拒单快照投影与审计。"""

from __future__ import annotations

import pytest
from sqlalchemy import func, select

from futures_trading.trading.application.execution import broker_sync as broker_sync_module
from futures_trading.trading.application.execution.broker_sync import (
    apply_broker_snapshot,
    apply_cancelled_orders_from_snapshot,
    cancelled_snapshot_keys,
)
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from tests.application._broker_sync_support import (
    _order_snapshot,
    _seed_account,
    _seed_order,
)

pytestmark = pytest.mark.asyncio


async def test_cancelled_snapshot_keys_require_5_and_submit_3() -> None:
    """只有 5/3 视为撤单终态；3/3、5/5 不得进入撤单修复集合。"""
    snapshot = {
        "orders": [
            {"OrderRef": "1", "FrontID": "1", "SessionID": "2", "OrderStatus": "5", "OrderSubmitStatus": "3"},
            {"OrderRef": "2", "FrontID": "1", "SessionID": "2", "OrderStatus": "3", "OrderSubmitStatus": "3"},
            {"OrderRef": "3", "FrontID": "1", "SessionID": "2", "OrderStatus": "5", "OrderSubmitStatus": "5"},
            {"OrderRef": "", "FrontID": "1", "SessionID": "2", "OrderStatus": "5", "OrderSubmitStatus": "3"},
        ]
    }
    assert cancelled_snapshot_keys(snapshot) == {(1, 2, "1")}


async def test_cancelled_snapshot_marks_active_order_and_writes_audit_once(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """本地活动 + 柜台 5/3 → CANCELLED；幂等，不重复写 audit、不删行。"""
    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    await _seed_order(
        db,
        account_id=account_id,
        order_id="manual-stale",
        order_ref="799708664",
        front_id=1,
        session_id=907630615,
        quantity="1",
    )
    snapshot = {
        "orders": [
            _order_snapshot(
                OrderRef="799708664",
                FrontID="1",
                SessionID="907630615",
                OrderStatus="5",
                OrderSubmitStatus="3",
                VolumeTotalOriginal="1",
                VolumeTraded="0",
            )
        ]
    }
    async with db.session() as session:
        changed = await apply_cancelled_orders_from_snapshot(session, snapshot, account_id=account_id)
    assert changed == ["manual-stale"]
    async with db.session() as session:
        order = (
            (await session.execute(select(models.Order).where(models.Order.order_id == "manual-stale"))).scalars().one()
        )
        audits = (
            (
                await session.execute(
                    select(models.AuditLog).where(models.AuditLog.action == "order.cancelled_from_broker_snapshot")
                )
            )
            .scalars()
            .all()
        )
    assert order.status == "CANCELLED"
    assert order.order_ref == "799708664"
    assert len(audits) == 1
    assert audits[0].detail["order_id"] == "manual-stale"
    assert audits[0].detail["broker_status"] == "5"

    # 第二次执行：已终态，不再变更、不再写审计
    async with db.session() as session:
        assert await apply_cancelled_orders_from_snapshot(session, snapshot, account_id=account_id) == []
    async with db.session() as session:
        audit_count = (
            await session.execute(
                select(func.count())
                .select_from(models.AuditLog)
                .where(models.AuditLog.action == "order.cancelled_from_broker_snapshot")
            )
        ).scalar_one()
    assert audit_count == 1


async def test_cancelled_snapshot_does_not_touch_normal_submitted_or_unmatched(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """3/3（正常挂单）与他单三件套不得被误标 CANCELLED。"""
    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    await _seed_order(
        db,
        account_id=account_id,
        order_id="manual-normal",
        order_ref="100",
        front_id=1,
        session_id=2,
        quantity="1",
    )
    snapshot = {
        "orders": [
            _order_snapshot(
                OrderRef="100",
                FrontID="1",
                SessionID="2",
                OrderStatus="3",
                OrderSubmitStatus="3",
            ),
            _order_snapshot(
                OrderRef="200",
                FrontID="1",
                SessionID="2",
                OrderStatus="5",
                OrderSubmitStatus="3",
            ),
        ]
    }
    async with db.session() as session:
        assert await apply_cancelled_orders_from_snapshot(session, snapshot, account_id=account_id) == []
    async with db.session() as session:
        order = (
            (await session.execute(select(models.Order).where(models.Order.order_id == "manual-normal")))
            .scalars()
            .one()
        )
    assert order.status == "SUBMITTED"


async def test_external_cancelled_order_snapshot_is_created_cancelled(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重启补拉遇到外部 5/3 订单，新建行即为 CANCELLED（不是 SUBMITTED）。"""
    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    stats = await apply_broker_snapshot(
        {
            "positions": [],
            "orders": [
                _order_snapshot(
                    OrderRef="799708664",
                    FrontID="1",
                    SessionID="907630615",
                    OrderStatus="5",
                    OrderSubmitStatus="3",
                    VolumeTotalOriginal="1",
                    VolumeTraded="0",
                )
            ],
            "trades": [],
        },
        account_id=account_id,
    )
    assert stats["external_orders"] == 1
    async with db.session() as session:
        order = (
            (await session.execute(select(models.Order).where(models.Order.order_id == "ctp:1:907630615:799708664")))
            .scalars()
            .one()
        )
    assert order.status == "CANCELLED"


async def test_external_submitted_order_snapshot_is_created_submitted(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """未撤单的 3/3（已接受挂单）仍落 SUBMITTED，不得误判 CANCELLED。"""
    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    stats = await apply_broker_snapshot(
        {
            "positions": [],
            "orders": [
                _order_snapshot(
                    OrderRef="798491937",
                    FrontID="1",
                    SessionID="828003465",
                    OrderStatus="3",
                    OrderSubmitStatus="3",
                    VolumeTotalOriginal="1",
                    VolumeTraded="0",
                )
            ],
            "trades": [],
        },
        account_id=account_id,
    )
    assert stats["external_orders"] == 1
    async with db.session() as session:
        order = (
            (await session.execute(select(models.Order).where(models.Order.order_id == "ctp:1:828003465:798491937")))
            .scalars()
            .one()
        )
    assert order.status == "SUBMITTED"


async def test_resync_snapshot_cancellation_writes_audit(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """重启同步（apply_broker_snapshot）把活动单置 CANCELLED 必须审计。"""
    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    await _seed_order(
        db,
        account_id=account_id,
        order_id="manual-resync-stale",
        order_ref="799708665",
        front_id=1,
        session_id=907630615,
        quantity="1",
    )
    await apply_broker_snapshot(
        {
            "positions": [],
            "orders": [
                _order_snapshot(
                    OrderRef="799708665",
                    FrontID="1",
                    SessionID="907630615",
                    OrderStatus="5",
                    OrderSubmitStatus="3",
                    VolumeTotalOriginal="1",
                    VolumeTraded="0",
                )
            ],
            "trades": [],
        },
        account_id=account_id,
    )
    async with db.session() as session:
        order = (
            (await session.execute(select(models.Order).where(models.Order.order_id == "manual-resync-stale")))
            .scalars()
            .one()
        )
        audits = (
            (
                await session.execute(
                    select(models.AuditLog).where(models.AuditLog.action == "order.cancelled_from_broker_snapshot")
                )
            )
            .scalars()
            .all()
        )
    assert order.status == "CANCELLED"
    assert len(audits) == 1
    assert audits[0].detail["path"] == "resync_snapshot"
    assert audits[0].detail["before_status"] == "SUBMITTED"


async def test_snapshot_reject_without_status_msg_keeps_readable_reason(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """快照拒单 StatusMsg 为空时落可读占位原因，不留 NULL。"""
    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    await _seed_order(
        db,
        account_id=account_id,
        order_id="manual-resync-rejected",
        order_ref="799708666",
        front_id=1,
        session_id=907630615,
        quantity="1",
    )
    await apply_broker_snapshot(
        {
            "positions": [],
            "orders": [
                _order_snapshot(
                    OrderRef="799708666",
                    FrontID="1",
                    SessionID="907630615",
                    OrderStatus="2",
                    OrderSubmitStatus="4",
                    StatusMsg="",
                    VolumeTotalOriginal="1",
                    VolumeTraded="0",
                )
            ],
            "trades": [],
        },
        account_id=account_id,
    )
    async with db.session() as session:
        order = (
            (await session.execute(select(models.Order).where(models.Order.order_id == "manual-resync-rejected")))
            .scalars()
            .one()
        )
    assert order.status == "REJECTED"
    assert order.reject_reason is not None
    assert "柜台未提供原因" in order.reject_reason
    assert "OrderSubmitStatus=4" in order.reject_reason
