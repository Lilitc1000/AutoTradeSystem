"""日切服务测试（M4-E-B）：21:00 边界、幂等、DailyPnl 写入。"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from futures_trading.trading.application import day_roll
from futures_trading.trading.infrastructure.persistence import models

pytestmark = pytest.mark.asyncio
CST = ZoneInfo("Asia/Shanghai")


async def _seed(db) -> None:
    async with db.session() as session:
        strategy = models.Strategy(
            strategy_id="stg-day",
            name="day roll",
            type="USER",
            universe=["rb"],
            status="READY",
        )
        session.add(strategy)
        await session.flush()
        session.add(
            models.StrategyInstance(
                instance_id="si-day",
                strategy_pk=strategy.id,
                param_version=1,
                mode="SIM",
                status="STOPPED",
                subscriptions=[{"symbol": "rb", "interval": "15m"}],
                state={},
                capital_slice=Decimal("1000000"),
                slice_peak=Decimal("1000000"),
                daily_pnl=Decimal("1200"),
            )
        )


async def test_before_21_skips(db, monkeypatch: pytest.MonkeyPatch) -> None:
    await _seed(db)
    monkeypatch.setattr(day_roll, "database", db)
    result = await day_roll.rollover_daily_pnl(datetime(2026, 11, 2, 9, 0, tzinfo=CST))
    assert result["rolled"] == 0
    async with db.session() as session:
        instance = (
            await session.execute(
                select(models.StrategyInstance).where(models.StrategyInstance.instance_id == "si-day")
            )
        ).scalar_one()
        assert instance.daily_pnl == Decimal("1200")


async def test_rollover_writes_daily_pnl_and_is_idempotent(db, monkeypatch: pytest.MonkeyPatch) -> None:
    await _seed(db)
    monkeypatch.setattr(day_roll, "database", db)
    moment = datetime(2026, 11, 2, 21, 0, tzinfo=CST)
    result = await day_roll.rollover_daily_pnl(moment)
    assert result["rolled"] == 1
    async with db.session() as session:
        rows = (await session.execute(select(models.DailyPnl))).scalars().all()
        assert len(rows) == 1
        assert rows[0].realized == Decimal("1200")
        assert rows[0].equity == Decimal("1001200")
        instance = (
            await session.execute(
                select(models.StrategyInstance).where(models.StrategyInstance.instance_id == "si-day")
            )
        ).scalar_one()
        assert instance.daily_pnl == Decimal("0")
    again = await day_roll.rollover_daily_pnl(moment)
    assert again["rolled"] == 0
    assert again["skipped"] == 1
