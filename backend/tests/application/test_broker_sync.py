"""柜台快照修复通道测试。

覆盖：
- 本地订单只有 OrderRef、缺 FrontID/SessionID 时按唯一 ref 复用并回填，
  不为同一柜台订单生成第二行；
- 多个候选时不猜测、明确告警；
- 成交已由 FillWriter 落库时补拉只刷新订单，不把 Volume 当累计成交量；
- 订单快照的 quantity 取 VolumeTotalOriginal，不取 VolumeTraded。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from futures_trading.trading.application.execution import broker_sync as broker_sync_module
from futures_trading.trading.application.execution.broker_sync import (
    apply_broker_snapshot,
)
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from tests.application._broker_sync_support import (
    _order_snapshot,
    _seed_account,
    _seed_order,
    _trade_date,
    _trade_snapshot,
)
from tests.support.protective import patch_protective_database

pytestmark = pytest.mark.asyncio


async def test_order_snapshot_backfills_missing_front_session_without_duplicate_row(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """本地缺三件套但 OrderRef 唯一 → 复用本地行并回填，不生成外部行。"""
    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    await _seed_order(
        db,
        account_id=account_id,
        order_id="local-1",
        order_ref="101",
        front_id=None,
        session_id=None,
        quantity="2",
    )
    stats = await apply_broker_snapshot(
        {"positions": [], "orders": [_order_snapshot()], "trades": []},
        account_id=account_id,
    )
    assert stats["external_orders"] == 0
    async with db.session() as session:
        orders = (await session.execute(select(models.Order))).scalars().all()
    assert len(orders) == 1
    assert orders[0].order_id == "local-1"
    assert orders[0].front_id == 1
    assert orders[0].session_id == 2
    assert orders[0].quantity == Decimal("2")


async def test_order_snapshot_with_other_session_does_not_merge_local_order(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """本地已有完整三件套但会话不同 → 这是另一笔柜台订单，不得合并。"""
    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    await _seed_order(
        db,
        account_id=account_id,
        order_id="local-old",
        order_ref="101",
        front_id=9,
        session_id=10,
        quantity="2",
    )
    stats = await apply_broker_snapshot(
        {"positions": [], "orders": [_order_snapshot()], "trades": []},
        account_id=account_id,
    )
    assert stats["external_orders"] == 1
    async with db.session() as session:
        orders = (await session.execute(select(models.Order))).scalars().all()
    assert {order.order_id for order in orders} == {"local-old", "ctp:1:2:101"}
    local = next(order for order in orders if order.order_id == "local-old")
    assert (local.front_id, local.session_id) == (9, 10)


async def test_order_snapshot_quantity_uses_volume_total_original(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """修复通道的委托量来自 VolumeTotalOriginal，不是 VolumeTraded。"""
    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    stats = await apply_broker_snapshot(
        {
            "positions": [],
            "orders": [
                _order_snapshot(
                    OrderRef="201",
                    OrderStatus="1",
                    VolumeTotalOriginal="3",
                    VolumeTraded="1",
                )
            ],
            "trades": [],
        },
        account_id=account_id,
    )
    assert stats["external_orders"] == 1
    async with db.session() as session:
        order = (
            (await session.execute(select(models.Order).where(models.Order.order_id == "ctp:1:2:201"))).scalars().one()
        )
    assert order.quantity == Decimal("3")
    assert order.filled_quantity == Decimal("1")


async def test_ambiguous_unbound_order_ref_with_full_three_tuple_creates_external_row(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OrderRef 命中多个缺三件套旧行时不猜旧行，但完整三件套快照必须建行。"""
    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    await _seed_order(
        db,
        account_id=account_id,
        order_id="local-a",
        order_ref="101",
        front_id=None,
        session_id=None,
        quantity="2",
    )
    await _seed_order(
        db,
        account_id=account_id,
        order_id="local-b",
        order_ref="101",
        front_id=None,
        session_id=None,
        quantity="3",
    )
    stats = await apply_broker_snapshot(
        {"positions": [], "orders": [_order_snapshot()], "trades": []},
        account_id=account_id,
    )
    assert stats["skipped"] == 0
    assert stats["external_orders"] == 1
    async with db.session() as session:
        orders = (await session.execute(select(models.Order))).scalars().all()
    assert {order.order_id for order in orders} == {
        "local-a",
        "local-b",
        "ctp:1:2:101",
    }
    created = next(order for order in orders if order.order_id == "ctp:1:2:101")
    assert (created.order_ref, created.front_id, created.session_id) == ("101", 1, 2)
    # 旧行不被误合并/误回填（OrderRef 歧义无法确认归属）
    assert all(
        order.order_ref == "101" and order.front_id is None
        for order in orders
        if order.order_id in {"local-a", "local-b"}
    )


async def test_existing_fill_is_not_written_as_order_filled_quantity(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一 trade_id 先 FillWriter 落库 → 补拉只刷新订单，成交量不虚高。"""
    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    order_pk = await _seed_order(
        db,
        account_id=account_id,
        order_id="local-1",
        order_ref="101",
        front_id=1,
        session_id=2,
        quantity="3",
        filled="1",
        status="PARTIAL",
    )
    async with db.session() as session:
        session.add(
            models.Trade(
                order_pk=order_pk,
                account_id=account_id,
                quantity=Decimal("1"),
                price=Decimal("3067"),
                commission=Decimal("12.5"),
                trade_id="TR-1",
                trade_date=_trade_date(),
                ts=datetime.now(UTC),
            )
        )
    stats = await apply_broker_snapshot(
        {
            "positions": [],
            "orders": [_order_snapshot(VolumeTotalOriginal="3", VolumeTraded="1", OrderStatus="1")],
            "trades": [_trade_snapshot(Volume="1")],
        },
        account_id=account_id,
    )
    assert stats["duplicates"] == 1
    assert stats["trades"] == 0
    async with db.session() as session:
        orders = (await session.execute(select(models.Order))).scalars().all()
        trade_count = (await session.execute(select(func.count()).select_from(models.Trade))).scalar_one()
    assert len(orders) == 1  # 不生成外部重复行
    assert trade_count == 1
    assert orders[0].quantity == Decimal("3")  # 委托量来自订单快照
    assert orders[0].filled_quantity == Decimal("1")  # 不被 Volume 当累计量
    assert orders[0].status == "PARTIAL"


async def test_missing_order_snapshot_creates_marked_placeholder(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """成交快照无订单快照时创建占位订单，标记委托量未知且不冒充 FILLED。"""
    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    stats = await apply_broker_snapshot(
        {
            "positions": [],
            "orders": [],
            "trades": [_trade_snapshot(OrderRef="301", TradeID="TR-301", Volume="2")],
        },
        account_id=account_id,
    )
    assert stats["trades"] == 1
    # 外部成交（无本地订单 → ctp: 键）单独计数，供对账 payload 展示。
    assert stats["external_orders"] == 0
    assert stats["external_trades"] == 1
    async with db.session() as session:
        orders = (await session.execute(select(models.Order))).scalars().all()
        trades = (await session.execute(select(models.Trade))).scalars().all()
    assert len(orders) == 1
    order = orders[0]
    assert order.order_id == "ctp:trade:301"
    assert order.status == "PARTIAL"
    assert "委托量未知" in str(order.reject_reason)
    assert order.quantity == Decimal("2")
    assert order.filled_quantity == Decimal("2")
    assert len(trades) == 1
    assert trades[0].quantity == Decimal("2")


async def test_order_snapshot_persists_broker_times_verbatim(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """快照的 InsertTime/TradingDay 原样落 orders，不拼日期/不转时区。"""
    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    snapshot = _order_snapshot(
        OrderRef="9001",
        FrontID="7",
        SessionID="8",
        InsertTime="09:01:02",
        TradingDay="20261114",
    )
    stats = await apply_broker_snapshot(
        {"positions": [], "orders": [snapshot], "trades": []},
        account_id=account_id,
    )
    assert stats["external_orders"] == 1
    async with db.session() as session:
        order = (await session.execute(select(models.Order))).scalars().one()
    assert order.broker_insert_time == "09:01:02"
    assert order.broker_trading_day == "20261114"


async def test_trade_placeholder_order_keeps_broker_trading_day(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """成交兜底订单无 InsertTime，但必须原样保留柜台 TradeDate。"""
    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    stats = await apply_broker_snapshot(
        {
            "positions": [],
            "orders": [],
            "trades": [_trade_snapshot(OrderRef="901", TradeID="TR-901", Volume="1", TradeDate="20261113")],
        },
        account_id=account_id,
    )
    assert stats["trades"] == 1
    async with db.session() as session:
        order = (await session.execute(select(models.Order))).scalars().one()
    assert order.order_id == "ctp:trade:901"
    assert order.broker_insert_time is None
    assert order.broker_trading_day == "20261113"


async def test_trade_snapshot_missing_commission_counts_and_warns(
    db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """真实 CTP 快照无 Commission，落 0 且统计 + 告警可追溯。"""
    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    with caplog.at_level("WARNING", logger=broker_sync_module.__name__):
        stats = await apply_broker_snapshot(
            {
                "positions": [],
                "orders": [_order_snapshot()],
                "trades": [_trade_snapshot()],
            },
            account_id=account_id,
        )
    assert stats["trades"] == 1
    assert stats["commission_missing"] == 1
    assert stats["commission_zero"] == 0
    async with db.session() as session:
        trade = (await session.execute(select(models.Trade))).scalars().one()
    assert trade.commission == Decimal("0")
    assert any(
        "成交补拉缺少手续费" in record.getMessage() and "TR-1" in record.getMessage() for record in caplog.records
    )


async def test_trade_snapshot_zero_commission_counts_and_warns(
    db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """防御分支：上游显式给 0 时单列统计（真实 CTP 不提供逐笔手续费）。"""
    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    with caplog.at_level("WARNING", logger=broker_sync_module.__name__):
        stats = await apply_broker_snapshot(
            {
                "positions": [],
                "orders": [_order_snapshot()],
                "trades": [_trade_snapshot(Commission="0")],
            },
            account_id=account_id,
        )
    assert stats["trades"] == 1
    assert stats["commission_missing"] == 0
    assert stats["commission_zero"] == 1
    async with db.session() as session:
        trade = (await session.execute(select(models.Trade))).scalars().one()
    assert trade.commission == Decimal("0")
    assert any(
        "成交补拉手续费为 0" in record.getMessage() and "TR-1" in record.getMessage() for record in caplog.records
    )


async def test_broker_snapshot_rebuilds_protective_orders_idempotently(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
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
        quantity="2",
        stop_loss_price="2950",
        take_profit_price="3150",
        trailing_mode="TICKS",
        trail_distance="5",
    )
    snapshot = {
        "positions": [],
        "orders": [_order_snapshot(VolumeTotalOriginal="2", VolumeTraded="2")],
        "trades": [_trade_snapshot(TradeID="TR-P0-2", Volume="2")],
    }
    first = await apply_broker_snapshot(snapshot, account_id=account_id)
    assert first["trades"] == 1
    async with db.session() as session:
        rows = (
            (
                await session.execute(
                    select(models.ProtectiveOrder).where(models.ProtectiveOrder.account_id == account_id)
                )
            )
            .scalars()
            .all()
        )
    assert {row.kind for row in rows} == {"STOP_LOSS", "TAKE_PROFIT"}
    assert {row.quantity for row in rows} == {Decimal("2")}
    assert {row.status for row in rows} == {"ARMED"}
    assert {row.parent_order_id for row in rows} == {"local-protected"}
    ids = {row.protective_id for row in rows}
    fields = {(row.kind, row.trailing_mode, row.trail_distance, row.trigger_price) for row in rows}
    assert ("STOP_LOSS", "TICKS", Decimal("5"), Decimal("2950")) in fields

    # 重复补拉：trade_id 幂等，保护单不重复创建
    second = await apply_broker_snapshot(snapshot, account_id=account_id)
    assert second["duplicates"] == 1
    async with db.session() as session:
        rows = (
            (
                await session.execute(
                    select(models.ProtectiveOrder).where(models.ProtectiveOrder.account_id == account_id)
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 2
    assert {row.protective_id for row in rows} == ids


async def test_broker_snapshot_without_protective_params_creates_no_bracket(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(broker_sync_module, "database", db)
    patch_protective_database(monkeypatch, db)
    account_id = await _seed_account(db)
    await _seed_order(
        db,
        account_id=account_id,
        order_id="local-plain",
        order_ref="101",
        front_id=1,
        session_id=2,
        quantity="2",
    )
    await apply_broker_snapshot(
        {
            "positions": [],
            "orders": [_order_snapshot(VolumeTotalOriginal="2", VolumeTraded="2")],
            "trades": [_trade_snapshot(TradeID="TR-PLAIN", Volume="2")],
        },
        account_id=account_id,
    )
    async with db.session() as session:
        count = (await session.execute(select(func.count()).select_from(models.ProtectiveOrder))).scalar_one()
    assert count == 0


async def test_ambiguous_trade_order_ref_is_skipped_not_merged(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """成交 OrderRef 对应多个本地订单时不猜测归属（跨会话误合并防护）。"""
    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    await _seed_order(
        db,
        account_id=account_id,
        order_id="local-a",
        order_ref="101",
        front_id=None,
        session_id=None,
        quantity="2",
    )
    await _seed_order(
        db,
        account_id=account_id,
        order_id="local-b",
        order_ref="101",
        front_id=None,
        session_id=None,
        quantity="3",
    )
    stats = await apply_broker_snapshot(
        {"positions": [], "orders": [], "trades": [_trade_snapshot(TradeID="TR-AMB")]},
        account_id=account_id,
    )
    assert stats["skipped"] == 1
    assert stats["trades"] == 0
    async with db.session() as session:
        count = (await session.execute(select(func.count()).select_from(models.Trade))).scalar_one()
    assert count == 0
