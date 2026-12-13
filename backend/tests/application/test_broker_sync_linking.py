"""柜台快照：业务键回填与外部订单链接。"""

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
    _insert_time_fields,
    _order_snapshot,
    _seed_account,
    _seed_order,
    _trade_date,
    _trade_snapshot,
)

pytestmark = pytest.mark.asyncio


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
    """多个无 OrderRef 的同业务键旧行不得让完整三件套快照被跳过。"""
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
    """端到端：歧义旧行 + 完整三件套快照 → 成交挂新行，首启对账 ok。

    复现该场景：两个无 OrderRef 旧行使业务键歧义；旧实现跳过订单快照，
    成交补拉因此创建 ``ctp:trade:501`` 占位单（缺 FrontID/SessionID），
    首启 order_diffs 非空。修复后快照建 ``ctp:1:2:501``，成交按 OrderRef
    关联该行，不产生占位订单，对账三类 diffs 为空。
    """
    from futures_trading.trading.application.execution.reconciliation import (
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
            "trades": [_trade_snapshot(OrderRef="501", TradeID="TR-501", Volume="1", Price="3067")],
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
    # 首启对账：成交按订单归属聚合后无 diff（本地 trade_date 与柜台一致）。
    assert (
        compare_trades(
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
        )
        == ()
    )


async def test_ctp_insert_time_is_parsed_as_beijing_time() -> None:
    """时间关联：CTP InsertTime 是北京时间，需转 UTC 再与 created_at 比较。"""
    parsed = broker_sync_module._ctp_insert_time({"InsertTime": "16:29:32", "TradingDay": "20261104"})
    assert parsed is not None
    assert parsed.isoformat() == "2026-11-04T08:29:32+00:00"


async def test_external_key_parser_supports_negative_session_id() -> None:
    from futures_trading.trading.application.execution.legacy_repair import parse_external_key

    assert parse_external_key("ctp:1:-334493262:780751196") == (1, -334493262, "780751196")
    assert parse_external_key("ctp:trade:388") is None


async def test_broker_snapshot_updates_manual_row_not_legacy_duplicate(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """合并后 manual 行与遗留重复行同三件套时，快照必须更新 manual 行。"""
    from futures_trading.trading.application.execution.reconciliation import (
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
            (await session.execute(select(models.Order).where(models.Order.order_id == "ctp:1:-334493262:780751196")))
            .scalars()
            .one()
        )
        external.reject_reason = LEGACY_DUPLICATE_REASON

    stats = await apply_broker_snapshot(
        {
            "positions": [],
            "orders": [_order_snapshot(OrderRef="780751196", FrontID="1", SessionID="-334493262")],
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


async def test_historical_filled_order_is_not_linked_by_business_key(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回归：历史 FILLED 订单（无 OrderRef）不得被同业务键外部单回填三件套。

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
    """完整三件套的外部单遇到同业务键历史 FILLED 行时另建外部行，不污染历史。"""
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
    """活动单（非终态）+ 唯一业务键 + 时间可校验 → 正常回填三件套。"""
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
    """快照无 InsertTime/TradingDay 时无法校验时间，不得按唯一业务键猜测。"""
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
    """缺 FrontID/SessionID 的快照不得回填历史终态行（即使 OrderRef 相同）。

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
