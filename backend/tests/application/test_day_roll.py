"""日切服务测试（M4-E-B）：21:00 边界、幂等、DailyPnl 写入。"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from futures_trading.common.risk_severity import RiskSeverity
from futures_trading.trading.application.settlement import day_roll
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


async def test_utc_cross_midnight_uses_cst_21h_boundary(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """UTC 输入也必须按 CST 21:00 判定：12:59:59 跳过，13:00 日切。"""
    await _seed(db)
    monkeypatch.setattr(day_roll, "database", db)
    skipped = await day_roll.rollover_daily_pnl(
        datetime(2026, 11, 2, 12, 59, 59, tzinfo=UTC)
    )
    assert skipped["rolled"] == 0
    rolled = await day_roll.rollover_daily_pnl(datetime(2026, 11, 2, 13, 0, tzinfo=UTC))
    assert rolled["rolled"] == 1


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


async def _seed_account_trade(
    db,
    *,
    instance_id: str,
    account_id: int,
    contract: str,
    price: str,
    quantity: str,
    order_suffix: str,
) -> None:
    async with db.session() as session:
        if await session.get(models.TradeAccount, account_id) is None:
            session.add(
                models.TradeAccount(
                    id=account_id,
                    name=f"acct-{account_id}",
                    broker_id="9999",
                    user_id=f"u-{account_id}",
                    encrypted_password="x",
                    md_front="tcp://md",
                    trade_front=f"tcp://td-{account_id}",
                )
            )
            await session.flush()
        order = models.Order(
            order_id=f"o-{order_suffix}",
            idempotency_key=f"k-{order_suffix}",
            account_id=account_id,
            instance_id=instance_id,
            contract=contract,
            symbol="rb",
            direction="LONG",
            offset="OPEN",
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
                ts=datetime(2026, 11, 2, 10, 0, tzinfo=CST),
            )
        )


async def test_rollover_isolates_accounts_and_is_idempotent(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A/B 两个账号分别写 DailyPnl，重复日切不新增行。"""
    async with db.session() as session:
        strategy = models.Strategy(
            strategy_id="stg-ab",
            name="day roll ab",
            type="USER",
            universe=["rb"],
            status="READY",
        )
        session.add(strategy)
        await session.flush()
        for suffix, pnl in (("a", "100"), ("b", "200")):
            session.add(
                models.StrategyInstance(
                    instance_id=f"si-{suffix}",
                    strategy_pk=strategy.id,
                    param_version=1,
                    mode="SIM",
                    status="STOPPED",
                    subscriptions=[{"symbol": "rb", "interval": "15m"}],
                    state={},
                    capital_slice=Decimal("1000000"),
                    slice_peak=Decimal("1000000"),
                    daily_pnl=Decimal(pnl),
                )
            )
    await _seed_account_trade(
        db,
        instance_id="si-a",
        account_id=101,
        contract="rb2701",
        price="3000",
        quantity="2",
        order_suffix="a",
    )
    await _seed_account_trade(
        db,
        instance_id="si-b",
        account_id=102,
        contract="rb2701",
        price="4000",
        quantity="5",
        order_suffix="b",
    )
    monkeypatch.setattr(day_roll, "database", db)
    moment = datetime(2026, 11, 2, 21, 0, tzinfo=CST)
    result = await day_roll.rollover_daily_pnl(moment)
    assert result["rolled"] == 2
    assert result["ambiguous"] == []
    async with db.session() as session:
        rows = (await session.execute(select(models.DailyPnl))).scalars().all()
    by_account = {row.account_id: row for row in rows}
    assert by_account[101].instance_id == "si-a"
    assert by_account[101].realized == Decimal("100")
    assert by_account[102].instance_id == "si-b"
    assert by_account[102].realized == Decimal("200")
    again = await day_roll.rollover_daily_pnl(moment)
    assert again["rolled"] == 0
    assert again["skipped"] == 2
    async with db.session() as session:
        assert (
            await session.execute(select(models.DailyPnl))
        ).scalars().all().__len__() == 2


async def test_rollover_skips_instance_with_multiple_accounts(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """跨账号实例不写 DailyPnl/不清零，同时停止实例并写 P0 风险事件。"""
    await _seed(db)
    await _seed_account_trade(
        db,
        instance_id="si-day",
        account_id=101,
        contract="rb2701",
        price="3000",
        quantity="1",
        order_suffix="amb-a",
    )
    await _seed_account_trade(
        db,
        instance_id="si-day",
        account_id=102,
        contract="rb2701",
        price="3100",
        quantity="1",
        order_suffix="amb-b",
    )
    monkeypatch.setattr(day_roll, "database", db)
    result = await day_roll.rollover_daily_pnl(datetime(2026, 11, 2, 21, 0, tzinfo=CST))
    assert result["rolled"] == 0
    assert result["ambiguous"] == ["si-day"]
    assert result["stopped"] == ["si-day"]
    async with db.session() as session:
        assert (await session.execute(select(models.DailyPnl))).scalars().all() == []
        instance = (
            await session.execute(
                select(models.StrategyInstance).where(
                    models.StrategyInstance.instance_id == "si-day"
                )
            )
        ).scalar_one()
        assert instance.daily_pnl == Decimal("1200")  # 运行期也不得被清零
        assert instance.status == "STOPPED"
        assert "跨多个交易账号" in str(instance.last_error)
        events = (
            await session.execute(
                select(models.RiskEvent).where(
                    models.RiskEvent.rule == day_roll.DAY_ROLL_ACCOUNT_AMBIGUOUS_RULE
                )
            )
        ).scalars().all()
        assert len(events) == 1
        assert events[0].severity == RiskSeverity.CRITICAL
        assert events[0].instance_id == "si-day"
        assert events[0].detail["account_ids"] == [101, 102]
        audits = (
            await session.execute(
                select(models.AuditLog).where(
                    models.AuditLog.action == "strategy.day_roll_account_ambiguous"
                )
            )
        ).scalars().all()
        assert len(audits) == 1

    # 重复日切：不重复写风险事件/审计，也不改变实例状态。
    again = await day_roll.rollover_daily_pnl(datetime(2026, 11, 2, 21, 0, tzinfo=CST))
    assert again["ambiguous"] == ["si-day"]
    assert again["stopped"] == []
    async with db.session() as session:
        events = (
            await session.execute(
                select(models.RiskEvent).where(
                    models.RiskEvent.rule == day_roll.DAY_ROLL_ACCOUNT_AMBIGUOUS_RULE
                )
            )
        ).scalars().all()
        assert len(events) == 1
