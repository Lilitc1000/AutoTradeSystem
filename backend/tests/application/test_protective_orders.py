"""M4-G-1：保护单表/状态机/owner 隔离。"""

from __future__ import annotations

from decimal import Decimal

import pytest

from futures_trading.common.errors import ValidationError
from futures_trading.common.security import hash_password
from futures_trading.trading.application import protective_order_service as service
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import ProtectiveOrder, TradeAccount, WebUser

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def protective_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(service, "database", db)
    return db


async def _seed(db: Database) -> tuple[int, int, int, int]:
    async with db.session() as session:
        a = WebUser(username="po-a", password_hash=hash_password("password8"), role="user")
        b = WebUser(username="po-b", password_hash=hash_password("password8"), role="user")
        session.add_all([a, b])
        await session.flush()
        ca = TradeAccount(
            owner_id=a.id, name="A", broker_id="9999", user_id="po-a", encrypted_password="x",
            app_id="", encrypted_auth_code="", md_front="tcp://a", trade_front="tcp://a",
        )
        cb = TradeAccount(
            owner_id=b.id, name="B", broker_id="9999", user_id="po-b", encrypted_password="x",
            app_id="", encrypted_auth_code="", md_front="tcp://b", trade_front="tcp://b",
        )
        session.add_all([ca, cb])
        await session.flush()
        return a.id, b.id, ca.id, cb.id


class TestProtectiveOrders:
    async def test_create_stop_and_take_profit(self, protective_db: Database) -> None:
        aid, _bid, ca, _cb = await _seed(protective_db)
        stop = await service.create_protective_order(
            account_id=ca, contract="rb2701", symbol="rb", position_direction="LONG",
            kind="STOP_LOSS", trigger_price=3000, quantity=1, owner_id=aid, created_by="a",
        )
        take = await service.create_protective_order(
            account_id=ca, contract="rb2701", symbol="rb", position_direction="LONG",
            kind="TAKE_PROFIT", trigger_price=3200, quantity=1, owner_id=aid,
            oco_group="oco-1", created_by="a",
        )
        assert stop["trigger_when"] == "LTE"
        assert take["trigger_when"] == "GTE"
        assert stop["status"] == "ARMED"
        assert take["oco_group"] == "oco-1"

    async def test_trailing_validation(self, protective_db: Database) -> None:
        aid, _bid, ca, _cb = await _seed(protective_db)
        with pytest.raises(ValidationError, match="trail_distance"):
            await service.create_protective_order(
                account_id=ca, contract="rb2701", symbol="rb", position_direction="LONG",
                kind="STOP_LOSS", trigger_price=3000, quantity=1, owner_id=aid,
                trailing_mode="TICKS",
            )

    async def test_trailing_stop_only_moves_favorably(self, protective_db: Database) -> None:
        aid, _bid, ca, _cb = await _seed(protective_db)
        row = await service.create_protective_order(
            account_id=ca, contract="rb2701", symbol="rb", position_direction="LONG",
            kind="STOP_LOSS", trigger_price=3000, quantity=1, owner_id=aid,
            trailing_mode="TICKS", trail_distance=10,
        )
        first = await service.advance_trailing_stop(
            row["id"], last_price=Decimal("3020"), tick_size=Decimal("1")
        )
        assert first is not None
        assert Decimal(first["trigger_price"]) == Decimal("3010")
        assert Decimal(first["trail_reference"]) == Decimal("3020")
        second = await service.advance_trailing_stop(
            row["id"], last_price=Decimal("3015"), tick_size=Decimal("1")
        )
        assert second is not None
        assert Decimal(second["trigger_price"]) == Decimal("3010")
        third = await service.advance_trailing_stop(
            row["id"], last_price=Decimal("3030"), tick_size=Decimal("1")
        )
        assert third is not None
        assert Decimal(third["trigger_price"]) == Decimal("3020")

    async def test_owner_isolated_and_admin_list(self, protective_db: Database) -> None:
        aid, bid, ca, cb = await _seed(protective_db)
        await service.create_protective_order(
            account_id=ca, contract="rb2701", symbol="rb", position_direction="LONG",
            kind="STOP_LOSS", trigger_price=3000, quantity=1, owner_id=aid,
        )
        own = await service.list_protective_orders(owner_id=bid, is_admin=False)
        assert own == []
        admin = await service.list_protective_orders(owner_id=999, is_admin=True)
        assert len(admin) == 1
        with pytest.raises(KeyError):
            await service.create_protective_order(
                account_id=cb, contract="rb2701", symbol="rb", position_direction="LONG",
                kind="STOP_LOSS", trigger_price=3000, quantity=1, owner_id=aid,
            )

    async def test_update_and_cancel_only_armed(self, protective_db: Database) -> None:
        aid, _bid, ca, _cb = await _seed(protective_db)
        row = await service.create_protective_order(
            account_id=ca, contract="rb2701", symbol="rb", position_direction="LONG",
            kind="STOP_LOSS", trigger_price=3000, quantity=1, owner_id=aid,
        )
        updated = await service.update_protective_order(
            row["id"], owner_id=aid, trigger_price=3010, quantity=2
        )
        assert updated["trigger_price"] == "3010"
        assert updated["quantity"] == "2"
        cancelled = await service.cancel_protective_order(row["id"], owner_id=aid)
        assert cancelled["status"] == "CANCELLED"
        with pytest.raises(ValidationError, match="不能撤销"):
            await service.cancel_protective_order(row["id"], owner_id=aid)
        async with protective_db.session() as session:
            db_row = await session.get(ProtectiveOrder, row["id"])
            assert db_row is not None and db_row.status == "CANCELLED"
