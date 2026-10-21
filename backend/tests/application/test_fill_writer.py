"""成交落库测试（P1）：FillWriter 持久化 trade.fill（upsert orders + append trades）。"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from futures_trading.trading.application import fill_writer as fill_writer_module
from futures_trading.trading.application.fill_writer import FillWriter
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database

pytestmark = pytest.mark.asyncio


@pytest.fixture
def writer(db: Database, monkeypatch: pytest.MonkeyPatch) -> FillWriter:
    """FillWriter + fixture DB 注入（与 test_trading_router 同款模式）。"""
    monkeypatch.setattr(fill_writer_module, "database", db)
    return FillWriter()


def _fill(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "order_id": "ord-1",
        "instance_id": "manual",
        "symbol": "rb",
        "contract": "rb2701",
        "direction": "LONG",
        "offset": "OPEN",
        "quantity": "2",
        "filled_quantity": "2",
        "avg_fill_price": "3067",
        "price": "3067",
        "commission": "12.5",
        "trade_id": "t-1",
        "status": "FILLED",
        "ts": "14:05:30",
    }
    payload.update(overrides)
    return payload


class TestFillWriter:
    async def test_persist_creates_order_and_trade(self, writer: FillWriter, db: Database) -> None:
        assert await writer.persist(_fill()) is True
        async with db.session() as session:
            orders = (await session.execute(select(models.Order))).scalars().all()
            trades = (await session.execute(select(models.Trade))).scalars().all()
        assert len(orders) == 1
        order = orders[0]
        assert order.order_id == "ord-1"
        assert order.idempotency_key == "fill:ord-1"
        assert order.instance_id == "manual"
        assert order.symbol == "rb"
        assert order.direction == "LONG"
        assert order.offset == "OPEN"
        assert order.status == "FILLED"
        assert order.quantity == Decimal("2")
        assert order.avg_fill_price == Decimal("3067")
        assert len(trades) == 1
        assert trades[0].price == Decimal("3067")
        assert trades[0].quantity == Decimal("2")
        assert trades[0].commission == Decimal("12.5")
        assert trades[0].ts.tzinfo is not None

    async def test_second_fill_updates_order_appends_trade(self, writer: FillWriter, db: Database) -> None:
        await writer.persist(_fill())
        await writer.persist(_fill(quantity="3", filled_quantity="3", price="3070", trade_id="t-2", status="PARTIAL"))
        async with db.session() as session:
            orders = (await session.execute(select(models.Order))).scalars().all()
            trades = (await session.execute(select(models.Trade))).scalars().all()
        assert len(orders) == 1  # upsert 而非新建
        assert orders[0].filled_quantity == Decimal("3")
        assert len(trades) == 2

    async def test_missing_order_id_skipped(self, writer: FillWriter, db: Database) -> None:
        assert await writer.persist(_fill(order_id="")) is False
        async with db.session() as session:
            count = (await session.execute(select(func.count()).select_from(models.Trade))).scalar_one()
        assert count == 0

    async def test_fill_ts_time_only_anchored_to_today(self, writer: FillWriter, db: Database) -> None:
        await writer.persist(_fill(ts="14:05:30"))
        async with db.session() as session:
            trade = (await session.execute(select(models.Trade))).scalars().one()
        now = datetime.now(UTC)
        assert trade.ts.date() == now.date()
        assert trade.ts.hour == 14  # 当天 14:05:30（CTP TradeTime 无日期）
