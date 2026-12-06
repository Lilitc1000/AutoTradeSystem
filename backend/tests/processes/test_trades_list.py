"""W12-B1-C06 成交列表（字段 / 合约与时间范围 / 归属）测试。

契约 §8.1.5：
- 列表项增加 ``order_id/instance_id/symbol/contract/direction/offset/pnl``；
- 新增 ``contract?``/``start?``/``end?``（ISO 时间），时间非法 422；
- ``account_id``/``limit`` 保留；归属 ``coalesce(trade.account_id, order.account_id)``；
- ``pnl`` 与 C06b 同口径（FIFO 今昨），不可算返回 null；既有字段与排序不变。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from futures_trading.trading.application import account_service as account_service_module
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import trading as trading_module
from futures_trading.trading.router import trading_shared

pytestmark = pytest.mark.asyncio

BASE_TS = datetime(2026, 11, 9, 2, 0, tzinfo=UTC)


def _admin() -> models.WebUser:
    return models.WebUser(id=1, username="admin", password_hash="x", role="admin")


async def _seed(db: Database) -> dict[str, int]:
    """两个用户/账号 + 开平成交 + 另一合约成交（时间递增）。"""
    async with db.session() as session:
        for user_id in (111, 112):
            session.add(
                models.WebUser(
                    id=user_id, username=f"trades-{user_id}", password_hash="x", role="user"
                )
            )
        await session.flush()
        for account_id, owner_id in ((311, 111), (312, 112)):
            session.add(
                models.TradeAccount(
                    id=account_id,
                    owner_id=owner_id,
                    name=f"trades-acct-{account_id}",
                    broker_id="9999",
                    user_id=f"trades-agent-{account_id}",
                    encrypted_password="x",
                    app_id="",
                    encrypted_auth_code="",
                    md_front="tcp://a",
                    trade_front=f"tcp://trades-{account_id}",
                    is_active=False,
                )
            )
        await session.flush()

        async def _order(
            order_id: str, account_id: int, contract: str, direction: str, offset: str
        ) -> models.Order:
            order = models.Order(
                order_id=order_id,
                idempotency_key=f"trades-k-{order_id}",
                account_id=account_id,
                instance_id="i-trades",
                contract=contract,
                symbol="".join(ch for ch in contract if not ch.isdigit()),
                direction=direction,
                offset=offset,
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal("3000"),
                status="FILLED",
                filled_quantity=Decimal("1"),
                broker_insert_time="21:00:01",
                broker_trading_day="20261109",
            )
            session.add(order)
            await session.flush()
            return order

        open_order = await _order("t-open", 311, "rb2701", "LONG", "OPEN")
        close_order = await _order("t-close", 311, "rb2701", "SHORT", "CLOSE")
        other_order = await _order("t-other", 312, "ag2701", "LONG", "OPEN")

        trades = [
            models.Trade(
                order_pk=open_order.id,
                account_id=311,
                quantity=Decimal("2"),
                price=Decimal("3000"),
                trade_id="L-T1",
                trade_date="20261109",
                ts=BASE_TS,
            ),
            models.Trade(
                order_pk=close_order.id,
                account_id=311,
                quantity=Decimal("1"),
                price=Decimal("3010"),
                trade_id="L-T2",
                trade_date="20261109",
                ts=BASE_TS + timedelta(hours=1),
            ),
            models.Trade(
                order_pk=other_order.id,
                account_id=312,
                quantity=Decimal("1"),
                price=Decimal("5000"),
                trade_id="L-T3",
                trade_date="20261109",
                ts=BASE_TS + timedelta(hours=2),
            ),
        ]
        session.add_all(trades)
        await session.flush()
        return {
            "open": int(trades[0].id),
            "close": int(trades[1].id),
            "other": int(trades[2].id),
        }


def _wire(monkeypatch: pytest.MonkeyPatch, db: Database) -> None:
    monkeypatch.setattr(trading_shared, "database", db)
    monkeypatch.setattr(account_service_module, "database", db)


async def test_list_trades_includes_order_fields_and_fifo_pnl(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(db)
    _wire(monkeypatch, db)

    result = await trading_module.list_trades(_admin(), account_id=311, limit=100)

    items = result["trades"]
    assert [item["trade_id"] for item in items] == ["L-T2", "L-T1"]  # ts DESC 不变
    latest = items[0]
    for field in (
        "order_id",
        "instance_id",
        "symbol",
        "contract",
        "direction",
        "offset",
        "pnl",
    ):
        assert field in latest
    assert latest["order_id"] == "t-close"
    assert latest["instance_id"] == "i-trades"
    assert latest["symbol"] == "rb"
    assert latest["contract"] == "rb2701"
    assert latest["direction"] == "SHORT"
    assert latest["offset"] == "CLOSE"
    # 开 2@3000 → 平 1@3010：FIFO 盈亏 10（与 C06b 同口径）
    assert items[0]["pnl"] == "10"
    assert items[1]["pnl"] is None  # 开仓单 not_applicable → null
    # 既有字段保留
    assert latest["quantity"] == "1"
    assert latest["price"] == "3010"
    assert latest["account_id"] == 311
    # P2-05：柜台时间与本地接收时间分开展示；旧/缺失行为 null。
    assert latest["broker_insert_time"] == "21:00:01"
    assert latest["broker_trading_day"] == "20261109"
    assert latest["local_received_at"] == latest["created_at"]


async def test_list_trades_contract_filter(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(db)
    _wire(monkeypatch, db)

    result = await trading_module.list_trades(
        _admin(), account_id=None, contract="rb2701", aggregate=True, limit=100
    )
    assert {item["contract"] for item in result["trades"]} == {"rb2701"}
    assert {item["trade_id"] for item in result["trades"]} == {"L-T1", "L-T2"}

    empty = await trading_module.list_trades(
        _admin(), account_id=None, contract="rb9999", aggregate=True, limit=100
    )
    assert empty["trades"] == []


async def test_list_trades_time_range_is_inclusive(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(db)
    _wire(monkeypatch, db)

    start = (BASE_TS + timedelta(hours=1)).isoformat()
    end = (BASE_TS + timedelta(hours=2)).isoformat()
    result = await trading_module.list_trades(
        _admin(), account_id=None, start=start, end=end, aggregate=True, limit=100
    )
    assert [item["trade_id"] for item in result["trades"]] == ["L-T3", "L-T2"]

    # K 线按范围只取平仓标记：pnl 仍要重放范围外的开仓成交
    only_close = await trading_module.list_trades(
        _admin(),
        account_id=311,
        start=(BASE_TS + timedelta(minutes=30)).isoformat(),
        end=end,
        limit=100,
    )
    assert [item["trade_id"] for item in only_close["trades"]] == ["L-T2"]
    assert only_close["trades"][0]["pnl"] == "10"


async def test_list_trades_invalid_time_is_422(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wire(monkeypatch, db)
    for kwargs in (
        {"start": "not-a-time"},
        {"end": "2026-13-40"},
        {"start": "2026-11-10T00:00:00", "end": "2026-11-09T00:00:00"},
    ):
        with pytest.raises(HTTPException) as exc:
            await trading_module.list_trades(_admin(), account_id=None, limit=100, **kwargs)
        assert exc.value.status_code == 422
        assert exc.value.detail["code"] in {
            "TRADE_TIME_INVALID",
            "TRADE_TIME_RANGE_INVALID",
        }


async def test_list_trades_rejects_other_users_account_as_404(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(db)
    _wire(monkeypatch, db)
    user_a = models.WebUser(id=111, username="trades-111", password_hash="x", role="user")

    with pytest.raises(HTTPException) as exc:
        await trading_module.list_trades(user_a, account_id=312, limit=100)
    assert exc.value.status_code == 404


async def test_list_trades_owner_coalesce_does_not_leak_cross_account(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """订单 A + 成交 B：归属按 coalesce，只出现在 B 账号下（P1-2）。"""
    async with db.session() as session:
        session.add(
            models.WebUser(id=121, username="trades-coalesce", password_hash="x", role="user")
        )
        await session.flush()
        for account_id in (411, 412):
            session.add(
                models.TradeAccount(
                    id=account_id,
                    owner_id=121,
                    name=f"coalesce-{account_id}",
                    broker_id="9999",
                    user_id=f"coalesce-agent-{account_id}",
                    encrypted_password="x",
                    app_id="",
                    encrypted_auth_code="",
                    md_front="tcp://a",
                    trade_front=f"tcp://coalesce-{account_id}",
                    is_active=False,
                )
            )
        await session.flush()
        order = models.Order(
            order_id="coalesce-o",
            idempotency_key="coalesce-k",
            account_id=411,
            instance_id="i-coalesce",
            contract="rb2701",
            symbol="rb",
            direction="LONG",
            offset="OPEN",
            quantity=Decimal("1"),
            price_type="LIMIT",
            limit_price=Decimal("3000"),
            status="FILLED",
            filled_quantity=Decimal("1"),
        )
        session.add(order)
        await session.flush()
        session.add(
            models.Trade(
                order_pk=order.id,
                account_id=412,
                quantity=Decimal("1"),
                price=Decimal("3000"),
                trade_id="C-T1",
                trade_date="20261109",
                ts=BASE_TS,
            )
        )
    _wire(monkeypatch, db)

    a = await trading_module.list_trades(_admin(), account_id=411, limit=100)
    b = await trading_module.list_trades(_admin(), account_id=412, limit=100)
    assert a["trades"] == []
    assert [item["trade_id"] for item in b["trades"]] == ["C-T1"]
    assert b["trades"][0]["contract"] == "rb2701"
    # P2-05：旧订单无柜台报单时间 → broker_insert_time 为 null，但键仍返回。
    assert b["trades"][0]["broker_insert_time"] is None
    assert b["trades"][0]["broker_trading_day"] == "20261109"
    assert b["trades"][0]["local_received_at"] is not None


async def test_list_trades_item_account_id_uses_coalesce(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """历史成交 account_id 为 NULL：列表项回显订单归属账号（与过滤/详情一致）。"""
    await _seed(db)
    async with db.session() as session:
        order = (
            await session.execute(
                select(models.Order).where(models.Order.order_id == "t-open")
            )
        ).scalars().one()
        session.add(
            models.Trade(
                order_pk=order.id,
                account_id=None,  # 历史/兼容行：归属只能来自订单
                quantity=Decimal("1"),
                price=Decimal("3000"),
                trade_id="L-NULL",
                trade_date="20261109",
                ts=BASE_TS + timedelta(hours=3),
            )
        )
    _wire(monkeypatch, db)

    result = await trading_module.list_trades(_admin(), account_id=311, limit=100)
    item = next(item for item in result["trades"] if item["trade_id"] == "L-NULL")
    assert item["account_id"] == 311
