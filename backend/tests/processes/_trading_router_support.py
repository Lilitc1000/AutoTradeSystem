"""交易域 API 测试共享种子、fixture 与账户替身。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from futures_trading.trading.application.execution.projections import trading_day_start
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database

pytestmark = pytest.mark.asyncio



def _admin() -> models.WebUser:
    return models.WebUser(id=1, username="admin", password_hash="x", role="admin")

async def _seed_account(db: Database, account_id: int, *, owner_id: int | None = None) -> None:
    """落一个交易账号（P2：admin 显式 account_id 也会校验账号存在）。"""
    async with db.session() as session:
        if owner_id is not None and await session.get(models.WebUser, owner_id) is None:
            session.add(
                models.WebUser(
                    id=owner_id,
                    username=f"seed-owner-{owner_id}",
                    password_hash="x",
                    role="user",
                )
            )
            await session.flush()
        session.add(
            models.TradeAccount(
                id=account_id,
                owner_id=owner_id,
                name=f"seed-acct-{account_id}",
                broker_id="9999",
                user_id=f"seed-user-{account_id}",
                encrypted_password="x",
                md_front="tcp://md",
                trade_front=f"tcp://td-{account_id}",
            )
        )
        await session.flush()

async def _clear_trade_ledger(db: Database) -> None:
    """清空 orders/trades（部分用例需要脱离 fixture 的默认种子数据）。"""
    from sqlalchemy import text

    async with db.engine.begin() as conn:
        await conn.execute(text("DELETE FROM trades"))
        await conn.execute(text("DELETE FROM orders"))

async def _seed_filled_trade(
    db: Database,
    *,
    account_id: int | None,
    instance_id: str,
    ts: datetime,
    contract: str = "rb2701",
    symbol: str = "rb",
    direction: str = "LONG",
    offset: str = "OPEN",
    quantity: str = "1",
    price: str = "3000",
) -> None:
    """落一条已成交订单 + 成交（P1 投影口径；account_id 同时写订单与成交）。"""
    from uuid import uuid4

    suffix = uuid4().hex[:12]
    async with db.session() as session:
        order = models.Order(
            order_id=f"o-{suffix}",
            idempotency_key=f"k-{suffix}",
            account_id=account_id,
            instance_id=instance_id,
            contract=contract,
            symbol=symbol,
            direction=direction,
            offset=offset,
            quantity=Decimal(quantity),
            price_type="LIMIT",
            limit_price=Decimal(price),
            status="FILLED",
            filled_quantity=Decimal(quantity),
            avg_fill_price=Decimal(price),
        )
        session.add(order)
        await session.flush()
        session.add(
            models.Trade(
                order_pk=order.id,
                account_id=account_id,
                quantity=Decimal(quantity),
                price=Decimal(price),
                ts=ts,
            )
        )
        await session.commit()

@pytest.fixture
async def trading_db():
    """建表 + 造交易域数据（trades 推导口径）；无 PG 时跳过。"""
    from tests.conftest import resolve_test_db_url

    url = resolve_test_db_url()
    from sqlalchemy import text

    from futures_trading.trading.infrastructure.persistence.base import Base

    db = Database(url)
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    # 今日交易日内的一笔成交（保证落在"今"桶）
    fill_ts = trading_day_start(datetime.now(UTC)) + timedelta(hours=1)
    async with db.session() as session:
        order = models.Order(
            order_id="o-1",
            idempotency_key="k-1",
            instance_id="i1",
            contract="rb2701",
            symbol="rb",
            direction="LONG",
            offset="OPEN",
            quantity=Decimal("3"),
            price_type="LIMIT",
            limit_price=Decimal("3050"),
            status="FILLED",
            filled_quantity=Decimal("3"),
            avg_fill_price=Decimal("3050"),
            broker_insert_time="09:01:02",
            broker_trading_day="20261114",
        )
        session.add(order)
        await session.flush()
        session.add(models.Trade(order_pk=order.id, quantity=Decimal("3"), price=Decimal("3050"), ts=fill_ts))
        session.add(
            models.DailyPnl(
                instance_id="i1",
                date=datetime(2026, 10, 20, tzinfo=UTC),
                realized=Decimal("1200"),
                unrealized=Decimal("-300"),
                equity=Decimal("101900"),
            )
        )
        await session.commit()
    yield db
    async with db.engine.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            await conn.execute(text(f'DELETE FROM "{table.name}"'))
    await db.dispose()
