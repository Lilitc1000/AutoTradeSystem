"""保护单服务：表/状态机/owner 隔离 + 契约 §8.1.6 校验。

契约 §8.1.6：
- 建单/改价前必须确认账号合约方向持仓（柜台快照优先，快照不可用 fail-closed）；
- 触发价按 tick_size 对齐、相对持仓均价边界校验；
- 新请求 trailing 一律 422；旧 trailing 行只读/可撤/不可编辑（不迁移）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from futures_trading.common.errors import ValidationError
from futures_trading.common.risk_severity import RiskSeverity
from futures_trading.trading.application.risk_protection import order_service as service
from futures_trading.trading.application.risk_protection import (
    query as protective_query,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    Order,
    RiskEvent,
    Trade,
)
from tests.application._protective_orders_support import (
    _legacy_trailing_row,
    _seed,
    _seed_fill,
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


class TestProtectiveOrders:
    async def test_create_stop_and_take_profit(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        stop = await service.create_protective_order(
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            position_direction="LONG",
            kind="STOP_LOSS",
            trigger_price=3000,
            quantity=1,
            owner_id=aid,
            created_by="a",
        )
        take = await service.create_protective_order(
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            position_direction="LONG",
            kind="TAKE_PROFIT",
            trigger_price=3200,
            quantity=1,
            owner_id=aid,
            oco_group="oco-1",
            created_by="a",
        )
        assert stop["trigger_when"] == "LTE"
        assert take["trigger_when"] == "GTE"
        assert stop["status"] == "ARMED"
        assert take["oco_group"] == "oco-1"

    async def test_create_rejects_trailing_as_deprecated(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        with pytest.raises(service.ProtectiveError) as exc:
            await service.create_protective_order(
                account_id=ca,
                contract="rb2701",
                symbol="rb",
                position_direction="LONG",
                kind="STOP_LOSS",
                trigger_price=3000,
                quantity=1,
                owner_id=aid,
                trailing_mode="TICKS",
                trail_distance=10,
            )
        assert exc.value.status_code == 422
        assert exc.value.code == "TRAILING_DEPRECATED"

    async def test_create_requires_position(self, holding: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        aid, _bid, ca, _cb = await _seed(holding)

        async def _empty(_account_id: int) -> tuple[list[dict[str, Any]], str, str]:
            return [], service.SNAPSHOT_OK, ""

        monkeypatch.setattr(protective_query, "_broker_position_snapshot", _empty)
        with pytest.raises(service.ProtectiveError) as exc:
            await service.create_protective_order(
                account_id=ca,
                contract="rb2701",
                symbol="rb",
                position_direction="LONG",
                kind="STOP_LOSS",
                trigger_price=3000,
                quantity=1,
                owner_id=aid,
            )
        assert exc.value.status_code == 409
        assert exc.value.code == "NO_POSITION"

    async def test_create_fails_closed_when_snapshot_unavailable(
        self, holding: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        aid, _bid, ca, _cb = await _seed(holding)

        async def _missing(_account_id: int) -> tuple[list[dict[str, Any]], str, str]:
            return [], service.SNAPSHOT_STALE, "快照已过期"

        monkeypatch.setattr(protective_query, "_broker_position_snapshot", _missing)
        with pytest.raises(service.ProtectiveError) as exc:
            await service.create_protective_order(
                account_id=ca,
                contract="rb2701",
                symbol="rb",
                position_direction="LONG",
                kind="STOP_LOSS",
                trigger_price=3000,
                quantity=1,
                owner_id=aid,
            )
        assert exc.value.status_code == 404
        assert exc.value.code == "POSITION_UNAVAILABLE"

    async def test_create_rejects_unaligned_tick(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        with pytest.raises(service.ProtectiveError) as exc:
            await service.create_protective_order(
                account_id=ca,
                contract="rb2701",
                symbol="rb",
                position_direction="LONG",
                kind="STOP_LOSS",
                trigger_price=Decimal("3000.5"),
                quantity=1,
                owner_id=aid,
            )
        assert exc.value.status_code == 422
        assert exc.value.code == "PRICE_NOT_ALIGNED_TICK"

    async def test_create_rejects_trigger_out_of_range(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        # 多头止损必须 ≤ 均价−1tick（3099），3100 越界。
        with pytest.raises(service.ProtectiveError) as exc:
            await service.create_protective_order(
                account_id=ca,
                contract="rb2701",
                symbol="rb",
                position_direction="LONG",
                kind="STOP_LOSS",
                trigger_price=3100,
                quantity=1,
                owner_id=aid,
            )
        assert exc.value.code == "TRIGGER_PRICE_OUT_OF_RANGE"
        # 空头止损必须 ≥ 均价+1tick（3151），3150 越界。
        with pytest.raises(service.ProtectiveError) as exc:
            await service.create_protective_order(
                account_id=ca,
                contract="hc2701",
                symbol="hc",
                position_direction="SHORT",
                kind="STOP_LOSS",
                trigger_price=3150,
                quantity=1,
                owner_id=aid,
            )
        assert exc.value.code == "TRIGGER_PRICE_OUT_OF_RANGE"

    async def test_create_accepts_boundary_prices(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        stop = await service.create_protective_order(
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            position_direction="LONG",
            kind="STOP_LOSS",
            trigger_price=3099,
            quantity=1,
            owner_id=aid,
        )
        assert stop["trigger_price"] == "3099"
        short_take = await service.create_protective_order(
            account_id=ca,
            contract="hc2701",
            symbol="hc",
            position_direction="SHORT",
            kind="TAKE_PROFIT",
            trigger_price=3149,
            quantity=1,
            owner_id=aid,
        )
        assert short_take["trigger_price"] == "3149"

    async def test_local_avg_price_merges_all_instances_higher(self, holding: Database) -> None:
        """多实例同合约同方向：合并均价 (3100+3200)/2=3150，而非首个实例 3100。"""
        aid, _bid, ca, _cb = await _seed(holding)
        async with holding.session() as session:
            await _seed_fill(
                session,
                ca,
                "rb2701",
                "LONG",
                "3200",
                instance_id="inst-high",
                tag="rb2701-LONG-high",
            )
        # 多头止损合法上界 = 3150 - 1 tick = 3149；若只看首个实例(3100) 会拒绝。
        stop = await service.create_protective_order(
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            position_direction="LONG",
            kind="STOP_LOSS",
            trigger_price=3149,
            quantity=1,
            owner_id=aid,
        )
        assert stop["trigger_price"] == "3149"
        # 再高 1 tick 即越界，反证合并均价确为 3150。
        with pytest.raises(service.ProtectiveError) as exc:
            await service.create_protective_order(
                account_id=ca,
                contract="rb2701",
                symbol="rb",
                position_direction="LONG",
                kind="STOP_LOSS",
                trigger_price=3150,
                quantity=1,
                owner_id=aid,
            )
        assert exc.value.code == "TRIGGER_PRICE_OUT_OF_RANGE"

    async def test_local_avg_price_merges_all_instances_lower(self, holding: Database) -> None:
        """多实例同合约同方向：合并均价 (3150+3050)/2=3100，而非首个实例 3150。"""
        aid, _bid, ca, _cb = await _seed(holding)
        async with holding.session() as session:
            await _seed_fill(
                session,
                ca,
                "hc2701",
                "SHORT",
                "3050",
                instance_id="inst-low",
                tag="hc2701-SHORT-low",
            )
        # 空头止损合法下界 = 3100 + 1 tick = 3101；若只看首个实例(3150) 会拒绝。
        stop = await service.create_protective_order(
            account_id=ca,
            contract="hc2701",
            symbol="hc",
            position_direction="SHORT",
            kind="STOP_LOSS",
            trigger_price=3101,
            quantity=1,
            owner_id=aid,
        )
        assert stop["trigger_price"] == "3101"
        with pytest.raises(service.ProtectiveError) as exc:
            await service.create_protective_order(
                account_id=ca,
                contract="hc2701",
                symbol="hc",
                position_direction="SHORT",
                kind="STOP_LOSS",
                trigger_price=3100,
                quantity=1,
                owner_id=aid,
            )
        assert exc.value.code == "TRIGGER_PRICE_OUT_OF_RANGE"

    async def test_local_avg_price_uses_coalesce_owner_for_mismatched_trade(self, holding: Database) -> None:
        """账号过滤用 coalesce(Trade.account_id, Order.account_id)：成交账号优先。"""
        _aid, _bid, ca, cb = await _seed(holding)
        async with holding.session() as session:
            order = Order(
                order_id="po-mismatch",
                idempotency_key="po-mismatch",
                account_id=ca,
                instance_id="manual",
                contract="ru2701",
                symbol="ru",
                direction="LONG",
                offset="OPEN",
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal("3200"),
                status="FILLED",
                filled_quantity=Decimal("1"),
                avg_fill_price=Decimal("3200"),
            )
            session.add(order)
            await session.flush()
            session.add(
                Trade(
                    order_pk=order.id,
                    account_id=cb,
                    quantity=Decimal("1"),
                    price=Decimal("3200"),
                    trade_id="PO-mismatch",
                    ts=datetime(2026, 11, 9, tzinfo=UTC),
                )
            )
            await session.flush()
            assert await service._local_avg_price(session, ca, "ru2701", "LONG") is None
            assert await service._local_avg_price(session, cb, "ru2701", "LONG") == Decimal("3200")

    async def test_create_derives_symbol_from_contract(self, holding: Database) -> None:
        """symbol 不得由客户端决定：不一致 422，空值从 contract 推导。"""
        aid, _bid, ca, _cb = await _seed(holding)
        with pytest.raises(ValidationError, match="symbol"):
            await service.create_protective_order(
                account_id=ca,
                contract="rb2701",
                symbol="au",
                position_direction="LONG",
                kind="STOP_LOSS",
                trigger_price=3000,
                quantity=1,
                owner_id=aid,
            )
        created = await service.create_protective_order(
            account_id=ca,
            contract="rb2701",
            symbol="",
            position_direction="LONG",
            kind="STOP_LOSS",
            trigger_price=3000,
            quantity=1,
            owner_id=aid,
        )
        assert created["symbol"] == "rb"
        assert created["contract"] == "rb2701"

    async def test_trailing_stop_only_moves_favorably(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        row_id = await _legacy_trailing_row(holding, aid, ca)
        first = await service.advance_trailing_stop(row_id, last_price=Decimal("3020"), tick_size=Decimal("1"))
        assert first is not None
        assert Decimal(first["trigger_price"]) == Decimal("3010")
        assert Decimal(first["trail_reference"]) == Decimal("3020")
        second = await service.advance_trailing_stop(row_id, last_price=Decimal("3015"), tick_size=Decimal("1"))
        assert second is not None
        assert Decimal(second["trigger_price"]) == Decimal("3010")
        third = await service.advance_trailing_stop(row_id, last_price=Decimal("3030"), tick_size=Decimal("1"))
        assert third is not None
        assert Decimal(third["trigger_price"]) == Decimal("3020")

    async def test_owner_isolated_and_admin_list(self, holding: Database) -> None:
        aid, bid, ca, cb = await _seed(holding)
        await service.create_protective_order(
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            position_direction="LONG",
            kind="STOP_LOSS",
            trigger_price=3000,
            quantity=1,
            owner_id=aid,
        )
        own = await service.list_protective_orders(owner_id=bid, is_admin=False)
        assert own == []
        admin = await service.list_protective_orders(owner_id=999, is_admin=True)
        assert len(admin) == 1
        with pytest.raises(KeyError):
            await service.create_protective_order(
                account_id=cb,
                contract="rb2701",
                symbol="rb",
                position_direction="LONG",
                kind="STOP_LOSS",
                trigger_price=3000,
                quantity=1,
                owner_id=aid,
            )

    async def test_list_exposes_latest_critical_risk_per_protective(self, holding: Database) -> None:
        """CTP-E：列表只读展示每张保护单最近一条 P0（非 P0 忽略）。"""
        aid, _bid, ca, _cb = await _seed(holding)
        row = await service.create_protective_order(
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            position_direction="LONG",
            kind="STOP_LOSS",
            trigger_price=3000,
            quantity=1,
            owner_id=aid,
        )
        pid = row["protective_id"]
        base = {"protective_id": pid, "account_id": ca, "contract": "rb2701"}
        async with holding.session() as session:
            session.add_all(
                [
                    RiskEvent(
                        rule="PROTECTIVE_QUOTE_UNAVAILABLE",
                        severity=RiskSeverity.CRITICAL,
                        detail={**base, "reason": "CTP/TQ 均无报价"},
                    ),
                    RiskEvent(
                        rule="PROTECTIVE_TD_UNAVAILABLE",
                        severity=RiskSeverity.CRITICAL,
                        detail={**base, "reason": "TD 会话未 Ready"},
                    ),
                    RiskEvent(
                        rule="PROTECTIVE_FALLBACK_REJECTED",
                        severity=RiskSeverity.HIGH,
                        detail={**base, "reason": "TQ 过期"},
                    ),
                ]
            )

        items = await service.list_protective_orders(owner_id=aid, is_admin=False)
        assert len(items) == 1
        item = items[0]
        # 按 risk_events.id 取最近一条；P1 不覆盖 P0。
        assert item["last_risk_rule"] == "PROTECTIVE_TD_UNAVAILABLE"
        assert item["last_risk_severity"] == RiskSeverity.CRITICAL
        assert item["last_risk_detail"]["reason"] == "TD 会话未 Ready"
        assert item["last_risk_at"] is not None
        # 只读展示不影响状态机。
        assert item["status"] == "ARMED"

    async def test_list_without_critical_risk_returns_null(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        await service.create_protective_order(
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            position_direction="LONG",
            kind="STOP_LOSS",
            trigger_price=3000,
            quantity=1,
            owner_id=aid,
        )
        item = (await service.list_protective_orders(owner_id=aid, is_admin=False))[0]
        assert item["last_risk_rule"] is None
        assert item["last_risk_severity"] is None
        assert item["last_risk_detail"] is None
        assert item["last_risk_at"] is None

    async def test_critical_risk_is_account_isolated(self, holding: Database) -> None:
        """CTP-E：A/B 各自保护单只展示本账号事件；错配 account 的事件忽略。"""
        aid, bid, ca, cb = await _seed(holding)
        async with holding.session() as session:
            await _seed_fill(session, cb, "rb2701", "LONG", "3100", tag="b-risk")
        row_a = await service.create_protective_order(
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            position_direction="LONG",
            kind="STOP_LOSS",
            trigger_price=3000,
            quantity=1,
            owner_id=aid,
        )
        row_b = await service.create_protective_order(
            account_id=cb,
            contract="rb2701",
            symbol="rb",
            position_direction="LONG",
            kind="STOP_LOSS",
            trigger_price=3000,
            quantity=1,
            owner_id=bid,
        )
        async with holding.session() as session:
            session.add_all(
                [
                    RiskEvent(
                        rule="PROTECTIVE_TD_UNAVAILABLE",
                        severity=RiskSeverity.CRITICAL,
                        detail={
                            "protective_id": row_a["protective_id"],
                            "account_id": ca,
                            "contract": "rb2701",
                            "reason": "A TD 不可用",
                        },
                    ),
                    RiskEvent(
                        rule="PROTECTIVE_QUOTE_UNAVAILABLE",
                        severity=RiskSeverity.CRITICAL,
                        detail={
                            "protective_id": row_b["protective_id"],
                            "account_id": cb,
                            "contract": "rb2701",
                            "reason": "B 行情不可用",
                        },
                    ),
                    # 错配账号的脏事件不得挂到 A 的保护单上。
                    RiskEvent(
                        rule="PROTECTIVE_TD_UNAVAILABLE",
                        severity=RiskSeverity.CRITICAL,
                        detail={
                            "protective_id": row_a["protective_id"],
                            "account_id": cb,
                            "contract": "rb2701",
                            "reason": "错配账号",
                        },
                    ),
                ]
            )

        a_items = await service.list_protective_orders(owner_id=aid, is_admin=False)
        b_items = await service.list_protective_orders(owner_id=bid, is_admin=False)
        assert [item["protective_id"] for item in a_items] == [row_a["protective_id"]]
        assert [item["protective_id"] for item in b_items] == [row_b["protective_id"]]
        assert a_items[0]["last_risk_detail"]["reason"] == "A TD 不可用"
        assert b_items[0]["last_risk_detail"]["reason"] == "B 行情不可用"
        admin_ca = await service.list_protective_orders(owner_id=999, is_admin=True, account_id=ca)
        assert [item["protective_id"] for item in admin_ca] == [row_a["protective_id"]]
