"""保护单：kind/oco_group 服务端列表过滤。"""

from __future__ import annotations

from decimal import Decimal

import pytest

from futures_trading.common.errors import ValidationError
from futures_trading.trading.application.risk_protection import order_service as service
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    ProtectiveOrder,
)
from tests.application._protective_orders_support import (
    _create_list_row,
    _seed,
    _seed_fill,
    _seed_filter_rows,
)
from tests.application._protective_orders_support import (
    holding as holding,
)
from tests.application._protective_orders_support import (
    protective_db as protective_db,
)

pytestmark = pytest.mark.asyncio

# 持仓均价：rb2701 多头 3100、空头 3150（tick_size=1）。
LONG_AVG = Decimal("3100")
SHORT_AVG = Decimal("3150")


class TestProtectiveOrderListFilters:
    """F-116/F-117：kind/oco_group 服务端 SQL 过滤，与 owner/account/status 同链路。"""

    async def test_list_filters_by_kind(self, holding: Database) -> None:
        aid, _bid, _ca, _cb, stop, take, hc_stop, hc_take = await _seed_filter_rows(holding)
        stops = await service.list_protective_orders(owner_id=aid, kind="STOP_LOSS")
        assert {row["protective_id"] for row in stops} == {
            stop["protective_id"],
            hc_stop["protective_id"],
        }
        takes = await service.list_protective_orders(owner_id=aid, kind="TAKE_PROFIT")
        assert {row["protective_id"] for row in takes} == {
            take["protective_id"],
            hc_take["protective_id"],
        }
        assert {row["kind"] for row in stops} == {"STOP_LOSS"}

    async def test_list_filters_by_oco_group(self, holding: Database) -> None:
        aid, _bid, _ca, _cb, _stop, take, _hc_stop, _hc_take = await _seed_filter_rows(holding)
        grouped = await service.list_protective_orders(owner_id=aid, oco_group="oco-filter")
        assert [row["protective_id"] for row in grouped] == [take["protective_id"]]
        assert grouped[0]["oco_group"] == "oco-filter"
        missing = await service.list_protective_orders(owner_id=aid, oco_group="oco-missing")
        assert missing == []

    async def test_list_combines_kind_and_status(self, holding: Database) -> None:
        aid, _bid, _ca, _cb, stop, _take, hc_stop, _hc_take = await _seed_filter_rows(holding)
        async with holding.session() as session:
            row = await session.get(ProtectiveOrder, stop["id"])
            assert row is not None
            row.status = "CANCELLED"
        armed = await service.list_protective_orders(owner_id=aid, kind="STOP_LOSS", status="ARMED")
        assert [row["protective_id"] for row in armed] == [hc_stop["protective_id"]]
        cancelled = await service.list_protective_orders(owner_id=aid, kind="STOP_LOSS", status="CANCELLED")
        assert [row["protective_id"] for row in cancelled] == [stop["protective_id"]]
        # 组合条件变窄后，TAKE_PROFIT 的 ARMED 腿不得混入。
        assert {row["kind"] for row in armed} == {"STOP_LOSS"}

    async def test_list_filters_keep_owner_isolation(self, holding: Database) -> None:
        aid, bid, _ca, _cb, *_rows = await _seed_filter_rows(holding)
        assert await service.list_protective_orders(owner_id=bid, kind="STOP_LOSS") == []
        # 管理员显式 owner_filter 仍生效；该 owner 无数据时过滤为空。
        admin_other = await service.list_protective_orders(
            owner_id=999, is_admin=True, kind="STOP_LOSS", owner_filter=bid
        )
        assert admin_other == []
        admin_all = await service.list_protective_orders(owner_id=999, is_admin=True, kind="TAKE_PROFIT")
        assert len(admin_all) == 2
        assert {row["owner_id"] for row in admin_all} == {aid}

    async def test_list_filters_keep_admin_account_filter(self, holding: Database) -> None:
        _aid, bid, ca, cb, stop, _take, hc_stop, _hc_take = await _seed_filter_rows(holding)
        async with holding.session() as session:
            await _seed_fill(session, cb, "rb2701", "LONG", "3100", tag="b-filter")
        b_stop = await _create_list_row(
            owner_id=bid,
            account_id=cb,
            kind="STOP_LOSS",
            contract="rb2701",
            direction="LONG",
            price="3000",
        )
        items = await service.list_protective_orders(owner_id=999, is_admin=True, account_id=ca, kind="STOP_LOSS")
        assert {row["protective_id"] for row in items} == {
            stop["protective_id"],
            hc_stop["protective_id"],
        }
        assert {row["account_id"] for row in items} == {ca}
        assert b_stop["protective_id"] not in {row["protective_id"] for row in items}

    async def test_list_rejects_invalid_filters(self, holding: Database) -> None:
        aid, _bid, _ca, _cb = await _seed(holding)
        with pytest.raises(ValidationError, match="kind"):
            await service.list_protective_orders(owner_id=aid, kind="BOGUS")
        with pytest.raises(ValidationError, match="oco_group"):
            await service.list_protective_orders(owner_id=aid, oco_group="   ")
