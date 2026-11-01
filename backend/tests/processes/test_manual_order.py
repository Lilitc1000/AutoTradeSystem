"""M3-e3 + P0 审计 + P1 平仓拆分测试：手动下单 API。

CLOSE 自动拆分走 trades 推导（db fixture 造仓，审计同样落真库）；
显式平今/平昨原样透传。OPEN 路径用 FakeDatabase/FakeBus（不碰 PG）。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from futures_trading.trading.application.projections import trading_day_start
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import manual_order as manual_module

pytestmark = pytest.mark.asyncio


class FakeBus:
    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []

    async def publish_order_command(self, payload: dict[str, Any]) -> None:
        self.published.append(payload)

    async def close(self) -> None:
        return None


class _FakeSession:
    """只记录 add()（审计落库的最小契约）。"""

    def __init__(self, sink: list[Any]) -> None:
        self._sink = sink

    def add(self, obj: Any) -> None:
        self._sink.append(obj)


class FakeDatabase:
    """替身 database：session() 异步上下文管理器 + 审计收集。"""

    def __init__(self) -> None:
        self.audits: list[Any] = []

    @asynccontextmanager
    async def session(self) -> AsyncIterator[_FakeSession]:
        yield _FakeSession(self.audits)


@pytest.fixture
def fake_bus(monkeypatch: pytest.MonkeyPatch) -> FakeBus:
    bus = FakeBus()
    monkeypatch.setattr(manual_module, "MessageBus", lambda *_a, **_k: bus)
    return bus


@pytest.fixture
def fake_db(monkeypatch: pytest.MonkeyPatch) -> FakeDatabase:
    db = FakeDatabase()
    monkeypatch.setattr(manual_module, "database", db)
    return db


@pytest.fixture
def fake_user() -> models.WebUser:
    return models.WebUser(username="admin", password_hash="pbkdf2_sha256$1$aa$bb", role="admin")


async def _seed_positions(
    db: Database,
    contract: str = "rb2701",
    lots_yesterday: str = "2",
    lots_today: str = "1",
) -> None:
    """造仓：昨 lots_yesterday 手 + 今 lots_today 手（rb2701 多 / i2701 多）。

    日期相对"现在"计算（21:00 交易日界），保证测试任何时刻跑都落在正确的今夕桶。
    """
    now = datetime.now(UTC)
    day_start = trading_day_start(now)
    async with db.session() as session:
        specs = [
            (lots_yesterday, day_start - timedelta(days=1), "3000"),
            (lots_today, day_start + timedelta(hours=1), "3100"),
        ]
        for lots, ts, price in specs:
            if Decimal(lots) <= 0:
                continue
            order = models.Order(
                order_id=f"seed-{contract}-{ts:%H%M%S}",
                idempotency_key=f"seed-{contract}-{ts:%H%M%S}",
                instance_id="manual",
                contract=contract,
                symbol="".join(ch for ch in contract if not ch.isdigit()),
                direction="LONG",
                offset="OPEN",
                quantity=Decimal(lots),
                price_type="LIMIT",
                limit_price=Decimal(price),
                status="FILLED",
                filled_quantity=Decimal(lots),
                avg_fill_price=Decimal(price),
            )
            session.add(order)
            await session.flush()
            session.add(models.Trade(order_pk=order.id, quantity=Decimal(lots), price=Decimal(price), ts=ts))


async def test_place_order_publishes_command(
    fake_bus: FakeBus, fake_db: FakeDatabase, fake_user: models.WebUser
) -> None:
    result = await manual_module.place_manual_order(
        manual_module.ManualOrderIn(
            contract="rb2701", direction="LONG", offset="OPEN", quantity=2, limit_price=Decimal("3067")
        ),
        fake_user,
    )
    assert result["accepted"] is True
    assert result["symbol"] == "rb"
    assert fake_bus.published[0]["contract"] == "rb2701"
    assert fake_bus.published[0]["quantity"] == "2"
    assert fake_bus.published[0]["limit_price"] == "3067"
    assert fake_bus.published[0]["instance_id"] == "manual"
    assert len(fake_db.audits) == 1  # P0：成功下单同时落审计


async def test_manual_orders_get_unique_signal_ids(
    fake_bus: FakeBus, fake_db: FakeDatabase, fake_user: models.WebUser
) -> None:
    """两笔完全相同的人工单必须生成不同 signal_id——否则幂等键冲突被出口丢弃。"""
    payload = manual_module.ManualOrderIn(
        contract="rb2701", direction="LONG", offset="OPEN", quantity=1, limit_price=Decimal("3067")
    )
    await manual_module.place_manual_order(payload, fake_user)
    await manual_module.place_manual_order(payload, fake_user)
    ids = [item["signal_id"] for item in fake_bus.published]
    assert len(ids) == 2
    assert all(ids)
    assert ids[0] != ids[1]
    assert fake_db.audits[0].detail["signal_id"] == ids[0]
    assert fake_db.audits[1].detail["signal_id"] == ids[1]


async def test_manual_order_writes_audit_log(
    fake_bus: FakeBus, fake_db: FakeDatabase, fake_user: models.WebUser
) -> None:
    """P0：人工下单全量审计，actor=当前登录用户（此前仅文档承诺、代码未落）。"""
    await manual_module.place_manual_order(
        manual_module.ManualOrderIn(
            contract="rb2701", direction="SHORT", offset="OPEN", quantity=3, limit_price=Decimal("3067")
        ),
        fake_user,
    )
    assert len(fake_db.audits) == 1
    audit = fake_db.audits[0]
    assert isinstance(audit, models.AuditLog)
    assert audit.action == "manual_order"
    assert audit.actor == "admin"
    assert audit.detail["contract"] == "rb2701"
    assert audit.detail["direction"] == "SHORT"
    assert audit.detail["quantity"] == "3"
    assert len(fake_bus.published) == 1


async def test_close_today_passes_through(fake_bus: FakeBus, fake_db: FakeDatabase, fake_user: models.WebUser) -> None:
    """SHFE 平今标志必须透传到出口（M2 平仓拆分的延续）。"""
    await manual_module.place_manual_order(
        manual_module.ManualOrderIn(
            contract="rb2701",
            direction="SHORT",
            offset="CLOSE_TODAY",
            quantity=1,
            limit_price=Decimal("3067"),
        ),
        fake_user,
    )
    assert fake_bus.published[0]["offset"] == "CLOSE_TODAY"
    assert len(fake_db.audits) == 1
    assert fake_db.audits[0].detail["offset"] == "CLOSE_TODAY"


async def test_unknown_contract_rejected(fake_bus: FakeBus, fake_db: FakeDatabase, fake_user: models.WebUser) -> None:
    from fastapi import HTTPException

    with pytest.raises(HTTPException, match="未知合约"):
        await manual_module.place_manual_order(
            manual_module.ManualOrderIn(contract="zz9999", direction="LONG", quantity=1, limit_price=Decimal("1")),
            fake_user,
        )
    assert fake_bus.published == []
    assert fake_db.audits == []  # 校验失败不落审计


async def test_limit_without_price_rejected(
    fake_bus: FakeBus, fake_db: FakeDatabase, fake_user: models.WebUser
) -> None:
    from fastapi import HTTPException

    with pytest.raises(HTTPException, match="限价单必须提供"):
        await manual_module.place_manual_order(
            manual_module.ManualOrderIn(contract="rb2701", direction="LONG", quantity=1),
            fake_user,
        )
    assert fake_bus.published == []
    assert fake_db.audits == []  # 校验失败不落审计


async def test_market_with_price_rejected(fake_bus: FakeBus, fake_db: FakeDatabase, fake_user: models.WebUser) -> None:
    from fastapi import HTTPException

    with pytest.raises(HTTPException, match="市价单不带限价"):
        await manual_module.place_manual_order(
            manual_module.ManualOrderIn(
                contract="rb2701",
                direction="LONG",
                quantity=1,
                price_type="MARKET",
                limit_price=Decimal("3067"),
            ),
            fake_user,
        )
    assert fake_bus.published == []
    assert fake_db.audits == []  # 校验失败不落审计


class TestCloseAutoSplit:
    """P1：offset=CLOSE 自动拆分（先开先平；SHFE 拆平昨+平今）。"""

    @pytest.fixture
    def wired(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> FakeBus:
        """真 PG（持仓推导 + 审计落库）+ FakeBus（不真发交易出口）。"""
        monkeypatch.setattr(manual_module, "database", db)
        bus = FakeBus()
        monkeypatch.setattr(manual_module, "MessageBus", lambda *_a, **_k: bus)
        return bus

    async def test_shfe_close_splits_yesterday_first(self, wired: FakeBus, db: Database) -> None:
        """昨2+今1 的 rb 多仓，SHFE 平 3 手 → 平昨 2 + 平今 1（先开先平）。"""
        await _seed_positions(db)
        result = await manual_module.place_manual_order(
            manual_module.ManualOrderIn(
                contract="rb2701", direction="SHORT", offset="CLOSE", quantity=3, limit_price=Decimal("3067")
            ),
            models.WebUser(username="admin", password_hash="x"),
        )
        plans = [(p["offset"], p["quantity"]) for p in result["plans"]]
        assert plans == [("CLOSE_YESTERDAY", "2"), ("CLOSE_TODAY", "1")]
        assert len(wired.published) == 2
        assert wired.published[0]["offset"] == "CLOSE_YESTERDAY"
        assert wired.published[0]["quantity"] == "2.0000"  # 总线协议：Decimal 原样（scale 4）
        assert wired.published[1]["offset"] == "CLOSE_TODAY"
        assert wired.published[1]["quantity"] == "1.0000"
        # 审计记录拆单计划
        async with db.session() as session:
            audits = (
                (await session.execute(select(models.AuditLog).where(models.AuditLog.action == "manual_order")))
                .scalars()
                .all()
            )
        assert len(audits) == 1
        assert audits[0].detail["plans"] == [["CLOSE_YESTERDAY", "2"], ["CLOSE_TODAY", "1"]]

    async def test_non_shfe_close_single(self, wired: FakeBus, db: Database) -> None:
        """i（大商所）不拆——单笔 CLOSE。"""
        await _seed_positions(db, contract="i2701")
        result = await manual_module.place_manual_order(
            manual_module.ManualOrderIn(
                contract="i2701", direction="SHORT", offset="CLOSE", quantity=3, limit_price=Decimal("800")
            ),
            models.WebUser(username="admin", password_hash="x"),
        )
        plans = [(p["offset"], p["quantity"]) for p in result["plans"]]
        assert plans == [("CLOSE", "3")]
        assert len(wired.published) == 1

    async def test_over_close_rejected_with_closeable(self, wired: FakeBus, db: Database) -> None:
        """可平不足 → 400 并告知可平量。"""
        from fastapi import HTTPException

        await _seed_positions(db)
        with pytest.raises(HTTPException, match="可平量不足") as exc_info:
            await manual_module.place_manual_order(
                manual_module.ManualOrderIn(
                    contract="rb2701", direction="SHORT", offset="CLOSE", quantity=5, limit_price=Decimal("3067")
                ),
                models.WebUser(username="admin", password_hash="x"),
            )
        assert "可平 3 手" in str(exc_info.value.detail)
        assert wired.published == []

    async def test_no_position_rejected(self, wired: FakeBus) -> None:
        """无持仓平仓 → 400。"""
        from fastapi import HTTPException

        with pytest.raises(HTTPException, match="可平量不足"):
            await manual_module.place_manual_order(
                manual_module.ManualOrderIn(
                    contract="rb2701", direction="SHORT", offset="CLOSE", quantity=1, limit_price=Decimal("3067")
                ),
                models.WebUser(username="admin", password_hash="x"),
            )
        assert wired.published == []
