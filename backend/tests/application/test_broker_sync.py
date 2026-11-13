"""柜台快照修复通道测试（W2-11 / P1-4 / P1-5）。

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
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select

from futures_trading.trading.application import broker_sync as broker_sync_module
from futures_trading.trading.application.broker_sync import (
    apply_broker_snapshot,
    apply_cancelled_orders_from_snapshot,
    cancelled_snapshot_keys,
)
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database

pytestmark = pytest.mark.asyncio


def _trade_date() -> str:
    return datetime.now(UTC).strftime("%Y%m%d")


def _insert_time_fields() -> dict[str, str]:
    """当前北京时间的 InsertTime/TradingDay（用于业务键回填的时间校验）。"""
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    return {
        "InsertTime": now.strftime("%H:%M:%S"),
        "TradingDay": now.strftime("%Y%m%d"),
    }


async def _seed_account(db: Database) -> int:
    async with db.session() as session:
        user = models.WebUser(
            username=f"broker-sync-{datetime.now(UTC).timestamp()}",
            password_hash="x",
            role="user",
        )
        session.add(user)
        await session.flush()
        account = models.TradeAccount(
            owner_id=user.id,
            name="broker-sync-account",
            broker_id="9999",
            user_id=f"broker-sync-{datetime.now(UTC).timestamp()}",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://a",
            trade_front="tcp://a",
        )
        session.add(account)
        await session.flush()
        return int(account.id)


async def _seed_order(
    db: Database,
    *,
    account_id: int,
    order_id: str,
    order_ref: str | None,
    front_id: int | None,
    session_id: int | None,
    quantity: str,
    filled: str = "0",
    status: str = "SUBMITTED",
    contract: str = "rb2701",
    stop_loss_price: str | None = None,
    take_profit_price: str | None = None,
    trailing_mode: str | None = None,
    trail_distance: str | None = None,
) -> int:
    async with db.session() as session:
        order = models.Order(
            order_id=order_id,
            idempotency_key=f"ctp:{order_id}",
            account_id=account_id,
            instance_id="manual",
            contract=contract,
            symbol="".join(ch for ch in contract if not ch.isdigit()),
            direction="LONG",
            offset="OPEN",
            quantity=Decimal(quantity),
            price_type="LIMIT",
            limit_price=Decimal("3067"),
            status=status,
            filled_quantity=Decimal(filled),
            order_ref=order_ref,
            front_id=front_id,
            session_id=session_id,
            stop_loss_price=(
                Decimal(stop_loss_price) if stop_loss_price is not None else None
            ),
            take_profit_price=(
                Decimal(take_profit_price) if take_profit_price is not None else None
            ),
            trailing_mode=trailing_mode,
            trail_distance=(
                Decimal(trail_distance) if trail_distance is not None else None
            ),
        )
        session.add(order)
        await session.flush()
        return int(order.id)


def _order_snapshot(**overrides: Any) -> dict[str, str]:
    payload = {
        "OrderRef": "101",
        "InstrumentID": "rb2701",
        "OrderStatus": "0",
        "OrderSubmitStatus": "0",
        "StatusMsg": "",
        "VolumeTotalOriginal": "2",
        "VolumeTraded": "2",
        "Direction": "0",
        "CombOffsetFlag": "0",
        "LimitPrice": "3067",
        "FrontID": "1",
        "SessionID": "2",
    }
    payload.update(overrides)
    return payload


def _trade_snapshot(**overrides: Any) -> dict[str, str]:
    payload = {
        "OrderRef": "101",
        "InstrumentID": "rb2701",
        "TradeID": "TR-1",
        "Volume": "2",
        "Price": "3067",
        "Direction": "0",
        "OffsetFlag": "0",
        "TradeDate": _trade_date(),
        "TradeTime": "10:00:00",
    }
    payload.update(overrides)
    return payload


async def test_order_snapshot_backfills_missing_front_session_without_duplicate_row(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-4：本地缺三件套但 OrderRef 唯一 → 复用本地行并回填，不生成外部行。"""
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
    """P1-4：本地已有完整三件套但会话不同 → 这是另一笔柜台订单，不得合并。"""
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
    """P0-3/P1-5：修复通道的委托量来自 VolumeTotalOriginal，不是 VolumeTraded。"""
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
            await session.execute(
                select(models.Order).where(models.Order.order_id == "ctp:1:2:201")
            )
        ).scalars().one()
    assert order.quantity == Decimal("3")
    assert order.filled_quantity == Decimal("1")


async def test_ambiguous_unbound_order_ref_with_full_three_tuple_creates_external_row(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B2：OrderRef 命中多个缺三件套旧行时不猜旧行，但完整三件套快照必须建行。"""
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
    """P1-5：同一 trade_id 先 FillWriter 落库 → 补拉只刷新订单，成交量不虚高。"""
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
        trade_count = (
            await session.execute(select(func.count()).select_from(models.Trade))
        ).scalar_one()
    assert len(orders) == 1  # 不生成外部重复行
    assert trade_count == 1
    assert orders[0].quantity == Decimal("3")  # 委托量来自订单快照
    assert orders[0].filled_quantity == Decimal("1")  # 不被 Volume 当累计量
    assert orders[0].status == "PARTIAL"


async def test_missing_order_snapshot_creates_marked_placeholder(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-5/P0-3：成交快照无订单快照时创建占位订单，标记委托量未知且不冒充 FILLED。"""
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


async def test_order_snapshot_persists_broker_times_verbatim(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2-05：快照的 InsertTime/TradingDay 原样落 orders，不拼日期/不转时区。"""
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


async def test_trade_placeholder_order_keeps_broker_trading_day(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2-05：成交兜底订单无 InsertTime，但必须原样保留柜台 TradeDate。"""
    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    stats = await apply_broker_snapshot(
        {
            "positions": [],
            "orders": [],
            "trades": [
                _trade_snapshot(
                    OrderRef="901", TradeID="TR-901", Volume="1", TradeDate="20261113"
                )
            ],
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
    """W2-07：真实 CTP 快照无 Commission，落 0 且统计 + 告警可追溯。"""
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
        "成交补拉缺少手续费" in record.getMessage() and "TR-1" in record.getMessage()
        for record in caplog.records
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
        "成交补拉手续费为 0" in record.getMessage() and "TR-1" in record.getMessage()
        for record in caplog.records
    )


# ---- 新 P0-2：补拉成交按订单表参数重建保护单（幂等） ----


async def test_broker_snapshot_rebuilds_protective_orders_idempotently(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from futures_trading.trading.application import protective_order_service as po_service

    monkeypatch.setattr(broker_sync_module, "database", db)
    monkeypatch.setattr(po_service, "database", db)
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
            await session.execute(
                select(models.ProtectiveOrder).where(
                    models.ProtectiveOrder.account_id == account_id
                )
            )
        ).scalars().all()
    assert {row.kind for row in rows} == {"STOP_LOSS", "TAKE_PROFIT"}
    assert {row.quantity for row in rows} == {Decimal("2")}
    assert {row.status for row in rows} == {"ARMED"}
    assert {row.parent_order_id for row in rows} == {"local-protected"}
    ids = {row.protective_id for row in rows}
    fields = {
        (row.kind, row.trailing_mode, row.trail_distance, row.trigger_price)
        for row in rows
    }
    assert ("STOP_LOSS", "TICKS", Decimal("5"), Decimal("2950")) in fields

    # 重复补拉：trade_id 幂等，保护单不重复创建
    second = await apply_broker_snapshot(snapshot, account_id=account_id)
    assert second["duplicates"] == 1
    async with db.session() as session:
        rows = (
            await session.execute(
                select(models.ProtectiveOrder).where(
                    models.ProtectiveOrder.account_id == account_id
                )
            )
        ).scalars().all()
    assert len(rows) == 2
    assert {row.protective_id for row in rows} == ids


async def test_broker_snapshot_without_protective_params_creates_no_bracket(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from futures_trading.trading.application import protective_order_service as po_service

    monkeypatch.setattr(broker_sync_module, "database", db)
    monkeypatch.setattr(po_service, "database", db)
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
        count = (
            await session.execute(
                select(func.count()).select_from(models.ProtectiveOrder)
            )
        ).scalar_one()
    assert count == 0


async def test_ambiguous_trade_order_ref_is_skipped_not_merged(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-4：成交 OrderRef 对应多个本地订单时不猜测归属（跨会话误合并防护）。"""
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
        count = (
            await session.execute(select(func.count()).select_from(models.Trade))
        ).scalar_one()
    assert count == 0


async def test_resync_keeps_rearmed_remaining_quantity_after_partial_close(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-2：部分平仓重武装后 resync 不得用父单累计成交量覆盖回剩余量。"""
    from futures_trading.trading.application import protective_order_service as po_service

    monkeypatch.setattr(broker_sync_module, "database", db)
    monkeypatch.setattr(po_service, "database", db)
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
                        select(models.TradeAccount.owner_id).where(
                            models.TradeAccount.id == account_id
                        )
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
                quantity=Decimal("4"),
                price=Decimal("2950"),
                trade_id="TR-CLOSE-4",
                trade_date=_trade_date(),
                ts=datetime.now(UTC),
            )
        )

    snapshot = {
        "positions": [],
        "orders": [
            _order_snapshot(VolumeTotalOriginal="10", VolumeTraded="10")
        ],
        "trades": [_trade_snapshot(TradeID="TR-PARENT-10", Volume="10")],
    }
    first = await apply_broker_snapshot(snapshot, account_id=account_id)
    assert first["trades"] == 1
    async with db.session() as session:
        row = (
            await session.execute(
                select(models.ProtectiveOrder).where(
                    models.ProtectiveOrder.protective_id == pid
                )
            )
        ).scalars().one()
    assert row.status == "ARMED"
    assert row.quantity == Decimal("6")  # 不是父单累计成交量 10

    # 重复补拉（父单成交重复）仍必须保持剩余量
    second = await apply_broker_snapshot(snapshot, account_id=account_id)
    assert second["duplicates"] == 1
    async with db.session() as session:
        row = (
            await session.execute(
                select(models.ProtectiveOrder).where(
                    models.ProtectiveOrder.protective_id == pid
                )
            )
        ).scalars().one()
    assert row.quantity == Decimal("6")


# ---- P0-D：closed == 0 时按父单累计成交量扩大保护量 ----


async def _seed_existing_protective(
    db: Database,
    *,
    account_id: int,
    parent_order_id: str,
    quantity: str,
    protective_id: str,
) -> None:
    async with db.session() as session:
        owner_id = (
            await session.execute(
                select(models.TradeAccount.owner_id).where(
                    models.TradeAccount.id == account_id
                )
            )
        ).scalar_one()
        session.add(
            models.ProtectiveOrder(
                protective_id=protective_id,
                owner_id=owner_id,
                account_id=account_id,
                contract="rb2701",
                symbol="rb",
                position_direction="LONG",
                kind="STOP_LOSS",
                trigger_price=Decimal("2950"),
                trigger_when="LTE",
                quantity=Decimal(quantity),
                parent_order_id=parent_order_id,
                status="ARMED",
            )
        )


async def test_resync_expands_protective_when_closed_zero_and_parent_fills_grew(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-D：父单停机期间新增成交且本单无平仓，重建后保护量必须增长。"""
    from futures_trading.trading.application import protective_order_service as po_service

    monkeypatch.setattr(broker_sync_module, "database", db)
    monkeypatch.setattr(po_service, "database", db)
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
            await session.execute(
                select(models.ProtectiveOrder).where(
                    models.ProtectiveOrder.protective_id == "po-grow"
                )
            )
        ).scalars().one()
    assert row.status == "ARMED"
    assert row.quantity == Decimal("10")  # closed == 0 → 父单累计成交量


async def test_resync_preserves_quantity_and_marks_untrusted_on_trade_skip(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-D：成交补拉有 skipped 时保留原剩余量，并写显式可信度标记。"""
    from futures_trading.trading.application import protective_order_service as po_service

    monkeypatch.setattr(broker_sync_module, "database", db)
    monkeypatch.setattr(po_service, "database", db)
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
            await session.execute(
                select(models.ProtectiveOrder).where(
                    models.ProtectiveOrder.protective_id == "po-trust"
                )
            )
        ).scalars().one()
    assert row.status == "ARMED"
    assert row.quantity == Decimal("4")  # 不可信：保留原剩余量
    assert "成交补拉不可信" in str(row.error)


# ---- P0-4：无 OrderRef 的本地订单关联柜台快照（不产生重复行） ----


async def test_order_snapshot_links_unbound_manual_order_without_duplicate_row(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """提交投影失败留下的 manual 行（无三字段）按业务键唯一关联，补三字段。

    现场：manual-923c... PARTIAL 无 OrderRef + ctp:1:-334493262:780751196
    FILLED 重复行。修复后必须只有一行，OrderRef/FrontID/SessionID 落库。
    """
    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    await _seed_order(
        db,
        account_id=account_id,
        order_id="manual-923c9683b1393acc9e4a81d9",
        order_ref=None,
        front_id=None,
        session_id=None,
        quantity="2",
        filled="2",
        status="PARTIAL",
    )
    snapshot = _order_snapshot(
        OrderRef="780751196",
        FrontID="1",
        SessionID="-334493262",
        **_insert_time_fields(),
    )
    stats = await apply_broker_snapshot(
        {"positions": [], "orders": [snapshot], "trades": []},
        account_id=account_id,
    )
    assert stats["external_orders"] == 0
    async with db.session() as session:
        rows = (await session.execute(select(models.Order))).scalars().all()
    assert len(rows) == 1
    row = rows[0]
    assert row.order_id == "manual-923c9683b1393acc9e4a81d9"
    assert row.order_ref == "780751196"
    assert row.front_id == 1
    assert row.session_id == -334493262  # SessionID 可以是负数
    assert row.status == "FILLED"


async def test_full_three_tuple_snapshot_creates_external_row_when_business_key_ambiguous(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B2：多个无 OrderRef 的同业务键旧行不得让完整三件套快照被跳过。"""
    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    for index in (1, 2):
        await _seed_order(
            db,
            account_id=account_id,
            order_id=f"manual-ambiguous-{index}",
            order_ref=None,
            front_id=None,
            session_id=None,
            quantity="2",
        )
    stats = await apply_broker_snapshot(
        {"positions": [], "orders": [_order_snapshot()], "trades": []},
        account_id=account_id,
    )
    # 多候选不猜旧行；但完整三件套快照必须落成新行（external）。
    assert stats["external_orders"] == 1
    assert stats["skipped"] == 0
    async with db.session() as session:
        rows = (await session.execute(select(models.Order))).scalars().all()
    assert {row.order_id for row in rows} == {
        "manual-ambiguous-1",
        "manual-ambiguous-2",
        "ctp:1:2:101",
    }
    created = next(row for row in rows if row.order_id == "ctp:1:2:101")
    assert (created.order_ref, created.front_id, created.session_id) == ("101", 1, 2)
    assert all(row.order_ref is None for row in rows if row.order_id.startswith("manual-"))


async def test_full_three_tuple_snapshot_links_trade_and_first_start_reconciles_ok(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B2 端到端：歧义旧行 + 完整三件套快照 → 成交挂新行，首启对账 ok。

    复现 W1-08：两个无 OrderRef 旧行使业务键歧义；旧实现跳过订单快照，
    成交补拉因此创建 ``ctp:trade:501`` 占位单（缺 FrontID/SessionID），
    首启 order_diffs 非空。修复后快照建 ``ctp:1:2:501``，成交按 OrderRef
    关联该行，不产生占位订单，对账三类 diffs 为空。
    """
    from futures_trading.trading.application.reconciliation import (
        BrokerOrder,
        BrokerTrade,
        compare_orders,
        compare_trades,
    )

    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    for index in (1, 2):
        await _seed_order(
            db,
            account_id=account_id,
            order_id=f"manual-old-{index}",
            order_ref=None,
            front_id=None,
            session_id=None,
            quantity="2",
            filled="2",
            status="FILLED",
        )
    stats = await apply_broker_snapshot(
        {
            "positions": [],
            "orders": [
                _order_snapshot(
                    OrderRef="501",
                    VolumeTotalOriginal="2",
                    VolumeTraded="1",
                    OrderStatus="1",
                )
            ],
            "trades": [
                _trade_snapshot(
                    OrderRef="501", TradeID="TR-501", Volume="1", Price="3067"
                )
            ],
        },
        account_id=account_id,
    )
    assert stats["external_orders"] == 1
    assert stats["external_trades"] == 1
    assert stats["trades"] == 1
    assert stats["skipped"] == 0

    async with db.session() as session:
        orders = (await session.execute(select(models.Order))).scalars().all()
        trades = (await session.execute(select(models.Trade))).scalars().all()
    by_id = {order.order_id: order for order in orders}
    assert "ctp:trade:501" not in by_id, "成交不得生成缺三件套的占位订单"
    created = by_id["ctp:1:2:501"]
    assert (created.order_ref, created.front_id, created.session_id) == ("501", 1, 2)
    assert created.status == "PARTIAL"
    assert len(trades) == 1
    assert trades[0].order_pk == created.id
    assert trades[0].quantity == Decimal("1")

    local_orders = [
        {
            "order_id": created.order_id,
            "contract": created.contract,
            "status": created.status,
            "quantity": str(created.quantity),
            "filled_quantity": str(created.filled_quantity),
            "order_ref": created.order_ref,
            "front_id": created.front_id,
            "session_id": created.session_id,
        }
    ]
    assert (
        compare_orders(
            local_orders,
            [
                BrokerOrder(
                    order_ref="501",
                    contract="rb2701",
                    status="PARTIAL",
                    quantity=Decimal("2"),
                    filled_quantity=Decimal("1"),
                    front_id=1,
                    session_id=2,
                )
            ],
        )
        == ()
    )
    # 首启对账（W1-08）：成交按订单归属聚合后无 diff（本地 trade_date 与柜台一致）。
    assert compare_trades(
        [
            {
                "contract": "rb2701",
                "direction": "LONG",
                "offset": "OPEN",
                "quantity": "1",
                "trade_date": _trade_date(),
                "ts": datetime.now(UTC).isoformat(),
            }
        ],
        [
            BrokerTrade(
                trade_id="TR-501",
                order_ref="501",
                contract="rb2701",
                direction="LONG",
                offset="OPEN",
                quantity=Decimal("1"),
                trade_date=_trade_date(),
            )
        ],
        trade_date=_trade_date(),
    ) == ()


async def test_ctp_insert_time_is_parsed_as_beijing_time() -> None:
    """P0-4 时间关联：CTP InsertTime 是北京时间，需转 UTC 再与 created_at 比较。"""
    parsed = broker_sync_module._ctp_insert_time(  # noqa: SLF001
        {"InsertTime": "16:29:32", "TradingDay": "20261104"}
    )
    assert parsed is not None
    assert parsed.isoformat() == "2026-11-04T08:29:32+00:00"


async def test_external_key_parser_supports_negative_session_id() -> None:
    from futures_trading.trading.application.legacy_repair import parse_external_key

    assert parse_external_key("ctp:1:-334493262:780751196") == (1, -334493262, "780751196")
    assert parse_external_key("ctp:trade:388") is None


async def test_broker_snapshot_updates_manual_row_not_legacy_duplicate(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-4：合并后 manual 行与遗留重复行同三件套时，快照必须更新 manual 行。"""
    from futures_trading.trading.application.reconciliation import (
        LEGACY_DUPLICATE_REASON,
    )

    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    await _seed_order(
        db,
        account_id=account_id,
        order_id="manual-merged",
        order_ref="780751196",
        front_id=1,
        session_id=-334493262,
        quantity="2",
        filled="0",
        status="PARTIAL",
    )
    await _seed_order(
        db,
        account_id=account_id,
        order_id="ctp:1:-334493262:780751196",
        order_ref="780751196",
        front_id=1,
        session_id=-334493262,
        quantity="2",
        filled="2",
        status="FILLED",
    )
    async with db.session() as session:
        external = (
            await session.execute(
                select(models.Order).where(
                    models.Order.order_id == "ctp:1:-334493262:780751196"
                )
            )
        ).scalars().one()
        external.reject_reason = LEGACY_DUPLICATE_REASON

    stats = await apply_broker_snapshot(
        {
            "positions": [],
            "orders": [
                _order_snapshot(
                    OrderRef="780751196", FrontID="1", SessionID="-334493262"
                )
            ],
            "trades": [],
        },
        account_id=account_id,
    )
    assert stats["external_orders"] == 0
    async with db.session() as session:
        rows = (await session.execute(select(models.Order))).scalars().all()
    assert len(rows) == 2
    manual = next(row for row in rows if row.order_id == "manual-merged")
    legacy = next(row for row in rows if row.order_id.startswith("ctp:"))
    assert manual.status == "FILLED"
    assert manual.filled_quantity == Decimal("2")
    assert legacy.reject_reason == LEGACY_DUPLICATE_REASON


# ---- B6：业务键回填必须非终态 + 时间可验证，历史终态订单不得被占用 ----


async def test_historical_filled_order_is_not_linked_by_business_key(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B6 回归：历史 FILLED 订单（无 OrderRef）不得被同业务键外部单回填三件套。

    现场：hc2701 外部订单 FrontID/SessionID 缺失，旧实现按唯一业务键把
    OrderRef=794360016 回填到 11-02 的历史 FILLED 订单 444。
    """
    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    await _seed_order(
        db,
        account_id=account_id,
        order_id="manual-historical-filled",
        order_ref=None,
        front_id=None,
        session_id=None,
        quantity="1",
        filled="1",
        status="FILLED",
        contract="hc2701",
    )
    stats = await apply_broker_snapshot(
        {
            "positions": [],
            # 外部 hc 单第一次快照缺 FrontID/SessionID，只有 OrderRef
            "orders": [
                _order_snapshot(
                    OrderRef="794360016",
                    InstrumentID="hc2701",
                    VolumeTotalOriginal="1",
                    VolumeTraded="0",
                    OrderStatus="5",
                    OrderSubmitStatus="3",
                    FrontID="",
                    SessionID="",
                    **_insert_time_fields(),
                )
            ],
            "trades": [],
        },
        account_id=account_id,
    )
    assert stats["skipped"] == 1
    assert stats["external_orders"] == 0
    async with db.session() as session:
        rows = (await session.execute(select(models.Order))).scalars().all()
    assert len(rows) == 1
    historical = rows[0]
    assert historical.order_id == "manual-historical-filled"
    assert historical.order_ref is None
    assert historical.front_id is None
    assert historical.session_id is None
    assert historical.status == "FILLED"


async def test_historical_filled_order_does_not_block_external_order_row(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B6：完整三件套的外部单遇到同业务键历史 FILLED 行时另建外部行，不污染历史。"""
    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    await _seed_order(
        db,
        account_id=account_id,
        order_id="manual-historical-filled",
        order_ref=None,
        front_id=None,
        session_id=None,
        quantity="1",
        filled="1",
        status="FILLED",
        contract="hc2701",
    )
    stats = await apply_broker_snapshot(
        {
            "positions": [],
            "orders": [
                _order_snapshot(
                    OrderRef="794360016",
                    InstrumentID="hc2701",
                    VolumeTotalOriginal="1",
                    VolumeTraded="0",
                    OrderStatus="5",
                    OrderSubmitStatus="3",
                    FrontID="1",
                    SessionID="557270514",
                    **_insert_time_fields(),
                )
            ],
            "trades": [],
        },
        account_id=account_id,
    )
    assert stats["external_orders"] == 1
    assert stats["skipped"] == 0
    async with db.session() as session:
        rows = (await session.execute(select(models.Order))).scalars().all()
    by_id = {row.order_id: row for row in rows}
    assert set(by_id) == {
        "manual-historical-filled",
        "ctp:1:557270514:794360016",
    }
    historical = by_id["manual-historical-filled"]
    assert historical.order_ref is None
    assert historical.front_id is None
    assert historical.session_id is None
    created = by_id["ctp:1:557270514:794360016"]
    assert (created.order_ref, created.front_id, created.session_id) == (
        "794360016",
        1,
        557270514,
    )


async def test_active_order_with_matching_time_is_linked_by_business_key(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B6：活动单（非终态）+ 唯一业务键 + 时间可校验 → 正常回填三件套。"""
    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    await _seed_order(
        db,
        account_id=account_id,
        order_id="manual-active",
        order_ref=None,
        front_id=None,
        session_id=None,
        quantity="1",
        status="SUBMITTED",
        contract="hc2701",
    )
    stats = await apply_broker_snapshot(
        {
            "positions": [],
            "orders": [
                _order_snapshot(
                    OrderRef="794360016",
                    InstrumentID="hc2701",
                    VolumeTotalOriginal="1",
                    VolumeTraded="0",
                    OrderStatus="3",
                    OrderSubmitStatus="3",
                    FrontID="1",
                    SessionID="557270514",
                    **_insert_time_fields(),
                )
            ],
            "trades": [],
        },
        account_id=account_id,
    )
    assert stats["external_orders"] == 0
    assert stats["skipped"] == 0
    async with db.session() as session:
        rows = (await session.execute(select(models.Order))).scalars().all()
    assert len(rows) == 1
    row = rows[0]
    assert row.order_id == "manual-active"
    assert row.order_ref == "794360016"
    assert row.front_id == 1
    assert row.session_id == 557270514


async def test_business_key_link_without_snapshot_time_is_skipped(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B6：快照无 InsertTime/TradingDay 时无法校验时间，不得按唯一业务键猜测。"""
    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    await _seed_order(
        db,
        account_id=account_id,
        order_id="manual-active",
        order_ref=None,
        front_id=None,
        session_id=None,
        quantity="1",
        status="SUBMITTED",
        contract="hc2701",
    )
    stats = await apply_broker_snapshot(
        {
            "positions": [],
            "orders": [
                _order_snapshot(
                    OrderRef="794360016",
                    InstrumentID="hc2701",
                    VolumeTotalOriginal="1",
                    VolumeTraded="0",
                    OrderStatus="3",
                    OrderSubmitStatus="3",
                    FrontID="",
                    SessionID="",
                )
            ],
            "trades": [],
        },
        account_id=account_id,
    )
    assert stats["skipped"] == 1
    assert stats["external_orders"] == 0
    async with db.session() as session:
        rows = (await session.execute(select(models.Order))).scalars().all()
    assert len(rows) == 1
    assert rows[0].order_ref is None


async def test_terminal_order_with_ref_is_not_backfilled_without_three_tuple(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B6：缺 FrontID/SessionID 的快照不得回填历史终态行（即使 OrderRef 相同）。

    OrderRef 是会话内递增号，跨会话可能复用；只有活动单才可能是等待补三件套
    的提交投影行。
    """
    monkeypatch.setattr(broker_sync_module, "database", db)
    account_id = await _seed_account(db)
    await _seed_order(
        db,
        account_id=account_id,
        order_id="manual-historical-filled",
        order_ref="794360016",
        front_id=None,
        session_id=None,
        quantity="1",
        filled="1",
        status="FILLED",
        contract="hc2701",
    )
    stats = await apply_broker_snapshot(
        {
            "positions": [],
            "orders": [
                _order_snapshot(
                    OrderRef="794360016",
                    InstrumentID="hc2701",
                    VolumeTotalOriginal="1",
                    VolumeTraded="0",
                    OrderStatus="5",
                    OrderSubmitStatus="3",
                    FrontID="",
                    SessionID="",
                    **_insert_time_fields(),
                )
            ],
            "trades": [],
        },
        account_id=account_id,
    )
    assert stats["skipped"] == 1
    assert stats["external_orders"] == 0
    async with db.session() as session:
        rows = (await session.execute(select(models.Order))).scalars().all()
    assert len(rows) == 1
    historical = rows[0]
    assert historical.order_ref == "794360016"
    assert historical.front_id is None
    assert historical.session_id is None
    assert historical.status == "FILLED"


# ---- B7：柜台撤单终态（OrderStatus=5 & OrderSubmitStatus=3） ----


async def test_cancelled_snapshot_keys_require_5_and_submit_3() -> None:
    """B7：只有 5/3 视为撤单终态；3/3、5/5 不得进入撤单修复集合。"""
    snapshot = {
        "orders": [
            {"OrderRef": "1", "FrontID": "1", "SessionID": "2",
             "OrderStatus": "5", "OrderSubmitStatus": "3"},
            {"OrderRef": "2", "FrontID": "1", "SessionID": "2",
             "OrderStatus": "3", "OrderSubmitStatus": "3"},
            {"OrderRef": "3", "FrontID": "1", "SessionID": "2",
             "OrderStatus": "5", "OrderSubmitStatus": "5"},
            {"OrderRef": "", "FrontID": "1", "SessionID": "2",
             "OrderStatus": "5", "OrderSubmitStatus": "3"},
        ]
    }
    assert cancelled_snapshot_keys(snapshot) == {(1, 2, "1")}


async def test_cancelled_snapshot_marks_active_order_and_writes_audit_once(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B7：本地活动 + 柜台 5/3 → CANCELLED；幂等，不重复写 audit、不删行。"""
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
        changed = await apply_cancelled_orders_from_snapshot(
            session, snapshot, account_id=account_id
        )
    assert changed == ["manual-stale"]
    async with db.session() as session:
        order = (
            await session.execute(
                select(models.Order).where(models.Order.order_id == "manual-stale")
            )
        ).scalars().one()
        audits = (
            await session.execute(
                select(models.AuditLog).where(
                    models.AuditLog.action == "order.cancelled_from_broker_snapshot"
                )
            )
        ).scalars().all()
    assert order.status == "CANCELLED"
    assert order.order_ref == "799708664"
    assert len(audits) == 1
    assert audits[0].detail["order_id"] == "manual-stale"
    assert audits[0].detail["broker_status"] == "5"

    # 第二次执行：已终态，不再变更、不再写审计
    async with db.session() as session:
        assert await apply_cancelled_orders_from_snapshot(
            session, snapshot, account_id=account_id
        ) == []
    async with db.session() as session:
        audit_count = (
            await session.execute(
                select(func.count()).select_from(models.AuditLog).where(
                    models.AuditLog.action == "order.cancelled_from_broker_snapshot"
                )
            )
        ).scalar_one()
    assert audit_count == 1


async def test_cancelled_snapshot_does_not_touch_normal_submitted_or_unmatched(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B7：3/3（正常挂单）与他单三件套不得被误标 CANCELLED。"""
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
                OrderRef="100", FrontID="1", SessionID="2",
                OrderStatus="3", OrderSubmitStatus="3",
            ),
            _order_snapshot(
                OrderRef="200", FrontID="1", SessionID="2",
                OrderStatus="5", OrderSubmitStatus="3",
            ),
        ]
    }
    async with db.session() as session:
        assert await apply_cancelled_orders_from_snapshot(
            session, snapshot, account_id=account_id
        ) == []
    async with db.session() as session:
        order = (
            await session.execute(
                select(models.Order).where(models.Order.order_id == "manual-normal")
            )
        ).scalars().one()
    assert order.status == "SUBMITTED"


async def test_external_cancelled_order_snapshot_is_created_cancelled(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B7：重启补拉遇到外部 5/3 订单，新建行即为 CANCELLED（不是 SUBMITTED）。"""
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
            await session.execute(
                select(models.Order).where(
                    models.Order.order_id == "ctp:1:907630615:799708664"
                )
            )
        ).scalars().one()
    assert order.status == "CANCELLED"


async def test_external_submitted_order_snapshot_is_created_submitted(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B7：未撤单的 3/3（已接受挂单）仍落 SUBMITTED，不得误判 CANCELLED。"""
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
            await session.execute(
                select(models.Order).where(
                    models.Order.order_id == "ctp:1:828003465:798491937"
                )
            )
        ).scalars().one()
    assert order.status == "SUBMITTED"


async def test_resync_snapshot_cancellation_writes_audit(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2-07：重启同步（apply_broker_snapshot）把活动单置 CANCELLED 必须审计。"""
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
            await session.execute(
                select(models.Order).where(
                    models.Order.order_id == "manual-resync-stale"
                )
            )
        ).scalars().one()
        audits = (
            await session.execute(
                select(models.AuditLog).where(
                    models.AuditLog.action == "order.cancelled_from_broker_snapshot"
                )
            )
        ).scalars().all()
    assert order.status == "CANCELLED"
    assert len(audits) == 1
    assert audits[0].detail["path"] == "resync_snapshot"
    assert audits[0].detail["before_status"] == "SUBMITTED"


async def test_snapshot_reject_without_status_msg_keeps_readable_reason(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2-04/B9：快照拒单 StatusMsg 为空时落可读占位原因，不留 NULL。"""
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
            await session.execute(
                select(models.Order).where(
                    models.Order.order_id == "manual-resync-rejected"
                )
            )
        ).scalars().one()
    assert order.status == "REJECTED"
    assert order.reject_reason is not None
    assert "柜台未提供原因" in order.reject_reason
    assert "OrderSubmitStatus=4" in order.reject_reason
