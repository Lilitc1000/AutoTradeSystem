"""M3-e3 + P0 测试：手动下单 API（校验 + 审计 + 投递 trade.order）。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import pytest

from futures_trading.trading.infrastructure.persistence import models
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


async def test_close_today_passes_through(
    fake_bus: FakeBus, fake_db: FakeDatabase, fake_user: models.WebUser
) -> None:
    """SHFE 平今标志必须透传到出口（M2 平仓拆分的延续）。"""
    await manual_module.place_manual_order(
        manual_module.ManualOrderIn(
            contract="rb2701", direction="SHORT", offset="CLOSE_TODAY", quantity=1,
            limit_price=Decimal("3067"),
        ),
        fake_user,
    )
    assert fake_bus.published[0]["offset"] == "CLOSE_TODAY"
    assert len(fake_db.audits) == 1
    assert fake_db.audits[0].detail["offset"] == "CLOSE_TODAY"


async def test_unknown_contract_rejected(
    fake_bus: FakeBus, fake_db: FakeDatabase, fake_user: models.WebUser
) -> None:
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


async def test_market_with_price_rejected(
    fake_bus: FakeBus, fake_db: FakeDatabase, fake_user: models.WebUser
) -> None:
    from fastapi import HTTPException

    with pytest.raises(HTTPException, match="市价单不带限价"):
        await manual_module.place_manual_order(
            manual_module.ManualOrderIn(
                contract="rb2701", direction="LONG", quantity=1,
            price_type="MARKET", limit_price=Decimal("3067"),
        ),
        fake_user,
    )
    assert fake_bus.published == []
    assert fake_db.audits == []  # 校验失败不落审计
