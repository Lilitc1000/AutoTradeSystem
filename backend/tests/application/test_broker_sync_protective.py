"""柜台快照：保护单重建、缩量与不可信标记。"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from futures_trading.trading.application.execution import broker_sync as broker_sync_module
from futures_trading.trading.application.execution.broker_sync import (
    apply_broker_snapshot,
)
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from tests.application._broker_sync_support import (
    _order_snapshot,
    _seed_account,
    _seed_existing_protective,
    _seed_order,
    _trade_date,
    _trade_snapshot,
)
from tests.support.protective import patch_protective_database

pytestmark = pytest.mark.asyncio


async def test_resync_keeps_rearmed_remaining_quantity_after_partial_close(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """部分平仓重武装后 resync 不得用父单累计成交量覆盖回剩余量。"""
    monkeypatch.setattr(broker_sync_module, "database", db)
    patch_protective_database(monkeypatch, db)
    account_id = await _seed_account(db)
    parent_pk = await _seed_order(
        db,
        account_id=account_id,
        order_id="local-protected",
        order_ref="101",
        front_id=1,
        session_id=2,
        quantity="10",
        filled="10",
        status="PARTIAL",
        stop_loss_price="2950",
    )
    assert parent_pk > 0

    pid = "po-rearmed"
    close_order = models.Order(
        order_id="protective-close-1",
        idempotency_key="protective-close-1",
        account_id=account_id,
        instance_id="manual",
        signal_id=f"protective-{pid}",
        contract="rb2701",
        symbol="rb",
        direction="SHORT",
        offset="CLOSE",
        quantity=Decimal("4"),
        price_type="LIMIT",
        limit_price=Decimal("2950"),
        status="FILLED",
        filled_quantity=Decimal("4"),
    )
    async with db.session() as session:
        session.add(
            models.ProtectiveOrder(
                protective_id=pid,
                owner_id=(
                    await session.execute(
                        select(models.TradeAccount.owner_id).where(models.TradeAccount.id == account_id)
                    )
                ).scalar_one(),
                account_id=account_id,
                contract="rb2701",
                symbol="rb",
                position_direction="LONG",
                kind="STOP_LOSS",
                trigger_price=Decimal("2950"),
                trigger_when="LTE",
                quantity=Decimal("6"),  # 10 手开仓，部分平仓 4 手后剩余保护量
                parent_order_id="local-protected",
                status="ARMED",
            )
        )
        session.add(close_order)
        await session.flush()
        session.add(
            models.Trade(
                order_pk=close_order.id,
                account_id=account_id,
                quantity=Decimal("4"),
                price=Decimal("2950"),
                trade_id="TR-CLOSE-4",
                trade_date=_trade_date(),
                ts=datetime.now(UTC),
            )
        )

    snapshot = {
        "positions": [],
        "orders": [_order_snapshot(VolumeTotalOriginal="10", VolumeTraded="10")],
        "trades": [_trade_snapshot(TradeID="TR-PARENT-10", Volume="10")],
    }
    first = await apply_broker_snapshot(snapshot, account_id=account_id)
    assert first["trades"] == 1
    async with db.session() as session:
        row = (
            (await session.execute(select(models.ProtectiveOrder).where(models.ProtectiveOrder.protective_id == pid)))
            .scalars()
            .one()
        )
    assert row.status == "ARMED"
    assert row.quantity == Decimal("6")  # 不是父单累计成交量 10

    # 重复补拉（父单成交重复）仍必须保持剩余量
    second = await apply_broker_snapshot(snapshot, account_id=account_id)
    assert second["duplicates"] == 1
    async with db.session() as session:
        row = (
            (await session.execute(select(models.ProtectiveOrder).where(models.ProtectiveOrder.protective_id == pid)))
            .scalars()
            .one()
        )
    assert row.quantity == Decimal("6")


async def test_resync_expands_protective_when_closed_zero_and_parent_fills_grew(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """父单停机期间新增成交且本单无平仓，重建后保护量必须增长。"""
    monkeypatch.setattr(broker_sync_module, "database", db)
    patch_protective_database(monkeypatch, db)
    account_id = await _seed_account(db)
    await _seed_order(
        db,
        account_id=account_id,
        order_id="local-protected",
        order_ref="101",
        front_id=1,
        session_id=2,
        quantity="10",
        filled="10",
        status="PARTIAL",
        stop_loss_price="2950",
    )
    await _seed_existing_protective(
        db,
        account_id=account_id,
        parent_order_id="local-protected",
        quantity="4",
        protective_id="po-grow",
    )
    snapshot = {
        "positions": [],
        "orders": [_order_snapshot(VolumeTotalOriginal="10", VolumeTraded="10")],
        "trades": [_trade_snapshot(TradeID="TR-PARENT-10", Volume="10")],
    }
    stats = await apply_broker_snapshot(snapshot, account_id=account_id)
    assert stats["trade_skipped"] == 0
    # 本地父单的补拉成交不是外部成交。
    assert stats["external_trades"] == 0
    async with db.session() as session:
        row = (
            (
                await session.execute(
                    select(models.ProtectiveOrder).where(models.ProtectiveOrder.protective_id == "po-grow")
                )
            )
            .scalars()
            .one()
        )
    assert row.status == "ARMED"
    assert row.quantity == Decimal("10")  # closed == 0 → 父单累计成交量


async def test_resync_preserves_quantity_and_marks_untrusted_on_trade_skip(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """成交补拉有 skipped 时保留原剩余量，并写显式可信度标记。"""
    monkeypatch.setattr(broker_sync_module, "database", db)
    patch_protective_database(monkeypatch, db)
    account_id = await _seed_account(db)
    await _seed_order(
        db,
        account_id=account_id,
        order_id="local-protected",
        order_ref="101",
        front_id=1,
        session_id=2,
        quantity="10",
        filled="10",
        status="PARTIAL",
        stop_loss_price="2950",
    )
    await _seed_existing_protective(
        db,
        account_id=account_id,
        parent_order_id="local-protected",
        quantity="4",
        protective_id="po-trust",
    )
    snapshot = {
        "positions": [],
        "orders": [_order_snapshot(VolumeTotalOriginal="10", VolumeTraded="10")],
        "trades": [
            _trade_snapshot(TradeID="TR-PARENT-10", Volume="10"),
            # 缺 TradeID：补拉无法幂等，必须标记本次重建不可信。
            _trade_snapshot(TradeID="", Volume="1"),
        ],
    }
    stats = await apply_broker_snapshot(snapshot, account_id=account_id)
    assert stats["trade_skipped"] == 1
    async with db.session() as session:
        row = (
            (
                await session.execute(
                    select(models.ProtectiveOrder).where(models.ProtectiveOrder.protective_id == "po-trust")
                )
            )
            .scalars()
            .one()
        )
    assert row.status == "ARMED"
    assert row.quantity == Decimal("4")  # 不可信：保留原剩余量
    assert "成交补拉不可信" in str(row.error)
