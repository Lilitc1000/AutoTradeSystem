"""R-26 交易工作台查询契约：订单/成交/持仓/保护单分页与筛选。

覆盖计划 §4.2-B：``page``/``limit``/``total``、稳定排序、``open``+``status``
互斥、成交时间范围与逆序 422、持仓账号隔离。直接调用路由函数（与既有
交易路由测试同口径），真 PG 由 ``db`` fixture 提供。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi import HTTPException

from futures_trading.trading.application import account_service as account_service_module
from futures_trading.trading.application import protective_order_service as protective_service
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import positions as positions_module
from futures_trading.trading.router import protective_orders as protective_router
from futures_trading.trading.router import trades as trades_module
from futures_trading.trading.router import trading as trading_module
from futures_trading.trading.router import trading_shared

pytestmark = pytest.mark.asyncio

BASE_TS = datetime(2026, 11, 9, 2, 0, tzinfo=UTC)


def _admin() -> models.WebUser:
    return models.WebUser(id=1, username="admin", password_hash="x", role="admin")


def _user(user_id: int, role: str = "user") -> models.WebUser:
    return models.WebUser(
        id=user_id, username=f"wb-{user_id}", password_hash="x", role=role
    )


async def _seed_owners_and_accounts(db: Database) -> None:
    """两个普通用户各一个账号（311/312）。"""
    async with db.session() as session:
        for user_id in (111, 112):
            session.add(_user(user_id))
        await session.flush()
        for account_id, owner_id in ((311, 111), (312, 112)):
            session.add(
                models.TradeAccount(
                    id=account_id,
                    owner_id=owner_id,
                    name=f"wb-acct-{account_id}",
                    broker_id="9999",
                    user_id=f"wb-agent-{account_id}",
                    encrypted_password="x",
                    app_id="",
                    encrypted_auth_code="",
                    md_front="tcp://a",
                    trade_front=f"tcp://t-{account_id}",
                    is_active=False,
                )
            )
        await session.flush()


async def _seed_order(
    db: Database,
    *,
    suffix: str,
    account_id: int | None,
    contract: str = "rb2701",
    direction: str = "LONG",
    offset: str = "OPEN",
    status: str = "PENDING",
    created_at: datetime = BASE_TS,
    quantity: Decimal = Decimal("1"),
    filled: Decimal = Decimal("0"),
    instance_id: str = "i-wb",
) -> models.Order:
    async with db.session() as session:
        order = models.Order(
            order_id=f"wb-o-{suffix}",
            idempotency_key=f"wb-k-{suffix}",
            account_id=account_id,
            instance_id=instance_id,
            contract=contract,
            symbol="".join(ch for ch in contract if not ch.isdigit()),
            direction=direction,
            offset=offset,
            quantity=quantity,
            price_type="LIMIT",
            limit_price=Decimal("3000"),
            status=status,
            filled_quantity=filled,
            created_at=created_at,
        )
        session.add(order)
        await session.flush()
        return order


async def _seed_trade(
    db: Database,
    *,
    order: models.Order,
    trade_id: str,
    ts: datetime = BASE_TS,
    quantity: Decimal = Decimal("1"),
) -> models.Trade:
    async with db.session() as session:
        trade = models.Trade(
            order_pk=order.id,
            account_id=order.account_id,
            quantity=quantity,
            price=Decimal("3000"),
            trade_id=trade_id,
            trade_date="20261109",
            ts=ts,
        )
        session.add(trade)
        await session.flush()
        return trade


def _wire_trading(monkeypatch: pytest.MonkeyPatch, db: Database) -> None:
    monkeypatch.setattr(trading_shared, "database", db)
    monkeypatch.setattr(account_service_module, "database", db)


@pytest.fixture
async def no_broker(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _empty(*_args: Any) -> tuple[list[dict[str, Any]], None, bool, bool, None]:
        return [], None, False, False, None

    monkeypatch.setattr(positions_module, "_broker_position_snapshot", _empty)


class TestOrdersPagination:
    async def test_page_total_and_stable_id_order(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_owners_and_accounts(db)
        _wire_trading(monkeypatch, db)
        # 同 created_at：排序必须以 id DESC 决胜，分页不漂移。
        orders = [
            await _seed_order(db, suffix=f"p{index}", account_id=311)
            for index in range(1, 6)
        ]

        first = await trading_module.list_orders(_admin(), aggregate=True, page=1, limit=2)
        second = await trading_module.list_orders(_admin(), aggregate=True, page=2, limit=2)
        last = await trading_module.list_orders(_admin(), aggregate=True, page=3, limit=2)

        assert first["total"] == 5
        assert (first["page"], first["limit"]) == (1, 2)
        expected_ids = [int(order.id) for order in reversed(orders)]
        assert [order["id"] for order in first["orders"]] == expected_ids[:2]
        assert [order["id"] for order in second["orders"]] == expected_ids[2:4]
        assert [order["id"] for order in last["orders"]] == expected_ids[4:]

    async def test_filters_and_total_are_post_filter(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_owners_and_accounts(db)
        _wire_trading(monkeypatch, db)
        await _seed_order(
            db, suffix="long", account_id=311, direction="LONG", offset="OPEN"
        )
        await _seed_order(
            db, suffix="short", account_id=311, direction="SHORT", offset="CLOSE"
        )
        await _seed_order(
            db,
            suffix="other-contract",
            account_id=311,
            contract="ag2701",
            direction="LONG",
        )

        long_orders = await trading_module.list_orders(
            _admin(), aggregate=True, direction="long", page=1, limit=20
        )
        assert {order["order_id"] for order in long_orders["orders"]} == {
            "wb-o-long",
            "wb-o-other-contract",
        }
        assert long_orders["total"] == 2

        close_orders = await trading_module.list_orders(
            _admin(), aggregate=True, offset="close", page=1, limit=20
        )
        assert [order["order_id"] for order in close_orders["orders"]] == ["wb-o-short"]
        assert close_orders["total"] == 1

        by_contract = await trading_module.list_orders(
            _admin(), aggregate=True, contract="ag2701", page=1, limit=20
        )
        assert [order["order_id"] for order in by_contract["orders"]] == [
            "wb-o-other-contract"
        ]
        assert by_contract["total"] == 1

    async def test_time_range_filter_and_reverse_is_422(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_owners_and_accounts(db)
        _wire_trading(monkeypatch, db)
        await _seed_order(
            db, suffix="early", account_id=311, created_at=BASE_TS
        )
        await _seed_order(
            db,
            suffix="late",
            account_id=311,
            created_at=BASE_TS + timedelta(hours=2),
        )

        picked = await trading_module.list_orders(
            _admin(),
            aggregate=True,
            start=(BASE_TS + timedelta(hours=1)).isoformat(),
            end=(BASE_TS + timedelta(hours=3)).isoformat(),
            page=1,
            limit=20,
        )
        assert [order["order_id"] for order in picked["orders"]] == ["wb-o-late"]
        assert picked["total"] == 1

        with pytest.raises(HTTPException) as exc:
            await trading_module.list_orders(
                _admin(),
                aggregate=True,
                start=(BASE_TS + timedelta(hours=2)).isoformat(),
                end=BASE_TS.isoformat(),
            )
        assert exc.value.status_code == 422
        assert exc.value.detail["code"] == "TRADE_TIME_RANGE_INVALID"

    async def test_open_with_status_conflict_is_422(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _wire_trading(monkeypatch, db)
        with pytest.raises(HTTPException) as exc:
            await trading_module.list_orders(
                _admin(), aggregate=True, open=True, status="PENDING"
            )
        assert exc.value.status_code == 422
        assert exc.value.detail["code"] == "ORDER_FILTER_CONFLICT"


class TestTradesPagination:
    async def test_page_total_and_stable_id_order(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_owners_and_accounts(db)
        _wire_trading(monkeypatch, db)
        order = await _seed_order(
            db,
            suffix="trades",
            account_id=311,
            status="FILLED",
            quantity=Decimal("3"),
            filled=Decimal("3"),
        )
        trades = [
            await _seed_trade(db, order=order, trade_id=f"T-{index}")
            for index in range(1, 4)
        ]

        first = await trades_module.list_trades(
            _admin(), account_id=311, page=1, limit=2
        )
        second = await trades_module.list_trades(
            _admin(), account_id=311, page=2, limit=2
        )

        assert first["total"] == 3
        assert (first["page"], first["limit"]) == (1, 2)
        expected_ids = [int(trade.id) for trade in reversed(trades)]
        assert [trade["id"] for trade in first["trades"]] == expected_ids[:2]
        assert [trade["id"] for trade in second["trades"]] == expected_ids[2:]

    async def test_direction_offset_and_time_range(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_owners_and_accounts(db)
        _wire_trading(monkeypatch, db)
        open_order = await _seed_order(
            db,
            suffix="t-open",
            account_id=311,
            direction="LONG",
            offset="OPEN",
            status="FILLED",
            filled=Decimal("1"),
        )
        close_order = await _seed_order(
            db,
            suffix="t-close",
            account_id=311,
            direction="SHORT",
            offset="CLOSE",
            status="FILLED",
            filled=Decimal("1"),
        )
        await _seed_trade(db, order=open_order, trade_id="T-OPEN", ts=BASE_TS)
        await _seed_trade(
            db,
            order=close_order,
            trade_id="T-CLOSE",
            ts=BASE_TS + timedelta(hours=1),
        )

        closes = await trades_module.list_trades(
            _admin(), account_id=311, offset="CLOSE", limit=20
        )
        assert [item["trade_id"] for item in closes["trades"]] == ["T-CLOSE"]
        assert closes["total"] == 1

        shorts = await trades_module.list_trades(
            _admin(), account_id=311, direction="short", limit=20
        )
        assert [item["trade_id"] for item in shorts["trades"]] == ["T-CLOSE"]

        ranged = await trades_module.list_trades(
            _admin(),
            account_id=311,
            start=(BASE_TS + timedelta(minutes=30)).isoformat(),
            end=(BASE_TS + timedelta(hours=2)).isoformat(),
            limit=20,
        )
        assert [item["trade_id"] for item in ranged["trades"]] == ["T-CLOSE"]
        assert ranged["total"] == 1

    async def test_reverse_time_range_is_422(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _wire_trading(monkeypatch, db)
        with pytest.raises(HTTPException) as exc:
            await trades_module.list_trades(
                _admin(),
                start=(BASE_TS + timedelta(hours=1)).isoformat(),
                end=BASE_TS.isoformat(),
            )
        assert exc.value.status_code == 422
        assert exc.value.detail["code"] == "TRADE_TIME_RANGE_INVALID"


class TestPositionsPagination:
    async def test_page_total_and_account_isolation(
        self,
        db: Database,
        monkeypatch: pytest.MonkeyPatch,
        no_broker: None,
    ) -> None:
        assert no_broker is None
        await _seed_owners_and_accounts(db)
        _wire_trading(monkeypatch, db)
        # 账号 311 两个合约、账号 312 一个合约。
        for suffix, contract in (("a", "rb2701"), ("b", "ag2701")):
            order = await _seed_order(
                db,
                suffix=f"pos-{suffix}",
                account_id=311,
                contract=contract,
                status="FILLED",
                filled=Decimal("1"),
            )
            await _seed_trade(db, order=order, trade_id=f"T-POS-{suffix}")
        other = await _seed_order(
            db,
            suffix="pos-other",
            account_id=312,
            contract="cu2701",
            status="FILLED",
            filled=Decimal("1"),
        )
        await _seed_trade(db, order=other, trade_id="T-POS-OTHER")

        user_a = _user(111)
        # 默认 self：只统计本人账号，total 不得混入他人持仓。
        first = await positions_module.list_positions(user_a, page=1, limit=1)
        second = await positions_module.list_positions(user_a, page=2, limit=1)

        assert first["total"] == 2
        assert (first["page"], first["limit"]) == (1, 1)
        # 稳定排序：合约 ASC；他人账号的 cu2701 不得混入分页结果。
        assert first["positions"][0]["contract"] == "ag2701"
        assert second["positions"][0]["contract"] == "rb2701"
        assert {item["contract"] for item in first["positions"]} == {"ag2701"}
        assert {item["contract"] for item in second["positions"]} == {"rb2701"}

        with pytest.raises(HTTPException) as exc:
            await positions_module.list_positions(user_a, account_id=312)
        assert exc.value.status_code == 404


class TestProtectivePagination:
    async def _seed(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[int, int]:
        await _seed_owners_and_accounts(db)
        monkeypatch.setattr(protective_service, "database", db)
        monkeypatch.setattr(protective_router, "database", db)
        monkeypatch.setattr(account_service_module, "database", db)
        async with db.session() as session:
            # 同 created_at：以 id DESC 决胜。
            for index in range(1, 4):
                session.add(
                    models.ProtectiveOrder(
                        protective_id=f"wb-po-{index}",
                        owner_id=111,
                        account_id=311,
                        contract="rb2701",
                        symbol="rb",
                        position_direction="LONG",
                        kind="STOP_LOSS",
                        trigger_price=Decimal("3000"),
                        trigger_when="LTE",
                        quantity=Decimal("1"),
                        status="CANCELLED" if index == 2 else "ARMED",
                        created_at=BASE_TS,
                    )
                )
            session.add(
                models.ProtectiveOrder(
                    protective_id="wb-po-other",
                    owner_id=112,
                    account_id=312,
                    contract="rb2701",
                    symbol="rb",
                    position_direction="LONG",
                    kind="STOP_LOSS",
                    trigger_price=Decimal("3000"),
                    trigger_when="LTE",
                    quantity=Decimal("1"),
                    status="ARMED",
                    created_at=BASE_TS,
                )
            )
            await session.flush()
        return 311, 312

    async def test_page_total_and_stable_id_order(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(db, monkeypatch)
        user_a = _user(111)

        first = await protective_router.list_all(user_a, page=1, limit=2)
        second = await protective_router.list_all(user_a, page=2, limit=2)

        assert first["total"] == 3
        assert (first["page"], first["limit"]) == (1, 2)
        assert [row["protective_id"] for row in first["protective_orders"]] == [
            "wb-po-3",
            "wb-po-2",
        ]
        assert [row["protective_id"] for row in second["protective_orders"]] == [
            "wb-po-1"
        ]

    async def test_status_filter_and_account_isolation(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ca, cb = await self._seed(db, monkeypatch)
        user_a = _user(111)

        armed = await protective_router.list_all(
            user_a, status="armed", page=1, limit=20
        )
        assert armed["total"] == 2
        assert {row["protective_id"] for row in armed["protective_orders"]} == {
            "wb-po-1",
            "wb-po-3",
        }

        # 账号隔离：他人账号越权统一 404，且不会因分页泄露。
        with pytest.raises(HTTPException) as exc:
            await protective_router.list_all(user_a, account_id=cb)
        assert exc.value.status_code == 404

        own = await protective_router.list_all(user_a, account_id=ca, page=1, limit=20)
        assert own["total"] == 3
        assert {row["account_id"] for row in own["protective_orders"]} == {ca}
