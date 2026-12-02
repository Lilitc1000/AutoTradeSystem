"""保护单服务：表/状态机/owner 隔离 + W12-B C07/C08 校验。

C07/C08（契约 §8.1.6）：
- 建单/改价前必须确认账号合约方向持仓（柜台快照优先，快照不可用 fail-closed）；
- 触发价按 tick_size 对齐、相对持仓均价边界校验；
- 新请求 trailing 一律 422；旧 trailing 行只读/可撤/不可编辑（不迁移）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from futures_trading.common.errors import ValidationError
from futures_trading.common.security import hash_password
from futures_trading.trading.application import protective_order_service as service
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    Order,
    ProtectiveOrder,
    RiskEvent,
    Trade,
    TradeAccount,
    WebUser,
)

pytestmark = pytest.mark.asyncio

# 持仓均价：rb2701 多头 3100、空头 3150（tick_size=1）。
LONG_AVG = Decimal("3100")
SHORT_AVG = Decimal("3150")


@pytest.fixture
async def protective_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(service, "database", db)
    return db


def _broker_rows() -> list[dict[str, Any]]:
    return [
        {"InstrumentID": "rb2701", "PosiDirection": "2", "Position": "1"},
        {"InstrumentID": "hc2701", "PosiDirection": "3", "Position": "1"},
    ]


@pytest.fixture
async def holding(
    protective_db: Database, monkeypatch: pytest.MonkeyPatch
) -> Database:
    """默认：柜台快照可用且有双向持仓（各测试可再覆盖快照状态）。"""

    async def _snapshot(_account_id: int) -> tuple[list[dict[str, Any]], str, str]:
        return _broker_rows(), service.SNAPSHOT_OK, ""

    monkeypatch.setattr(service, "_broker_position_snapshot", _snapshot)
    return protective_db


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
        await _seed_fill(session, ca.id, "rb2701", "LONG", "3100")
        await _seed_fill(session, ca.id, "hc2701", "SHORT", "3150")
        return a.id, b.id, ca.id, cb.id


async def _seed_fill(
    session: Any,
    account_id: int,
    contract: str,
    direction: str,
    price: str,
    *,
    instance_id: str = "manual",
    tag: str | None = None,
) -> None:
    """写入一笔开仓成交；tag 用于同合约同方向多实例时保持订单/成交号唯一。"""
    symbol = "".join(ch for ch in contract if not ch.isdigit())
    unique = tag or f"{contract}-{direction}"
    order = Order(
        order_id=f"po-open-{unique}",
        idempotency_key=f"po-open-{unique}",
        account_id=account_id, instance_id=instance_id, contract=contract, symbol=symbol,
        direction=direction, offset="OPEN", quantity=Decimal("1"), price_type="LIMIT",
        limit_price=Decimal(price), status="FILLED", filled_quantity=Decimal("1"),
    )
    session.add(order)
    await session.flush()
    session.add(
        Trade(
            order_pk=order.id, account_id=account_id, quantity=Decimal("1"),
            price=Decimal(price), trade_id=f"PO-{unique}",
            ts=datetime(2026, 11, 9, tzinfo=UTC),
        )
    )
    await session.flush()


async def _legacy_trailing_row(db: Database, owner_id: int, account_id: int) -> int:
    """直接插入旧 trailing 行（历史数据可读可撤，不迁移）。"""
    async with db.session() as session:
        row = ProtectiveOrder(
            protective_id="po-legacy-trail", owner_id=owner_id, account_id=account_id,
            contract="rb2701", symbol="rb", position_direction="LONG", kind="STOP_LOSS",
            trigger_price=Decimal("3000"), trigger_when="LTE", quantity=Decimal("1"),
            trailing_mode="TICKS", trail_distance=Decimal("10"), status="ARMED",
        )
        session.add(row)
        await session.flush()
        return int(row.id)


async def _strategy_row(
    db: Database,
    owner_id: int,
    account_id: int,
    *,
    instance_id: str = "strat-rb-1",
    protective_id: str = "po-strategy-1",
    kind: str = "STOP_LOSS",
    trigger_price: str = "3000",
) -> int:
    """直接插入策略维护的保护单（``instance_id`` 非空）。"""
    async with db.session() as session:
        row = ProtectiveOrder(
            protective_id=protective_id, owner_id=owner_id, account_id=account_id,
            instance_id=instance_id, contract="rb2701", symbol="rb",
            position_direction="LONG", kind=kind, trigger_price=Decimal(trigger_price),
            trigger_when="LTE" if kind == "STOP_LOSS" else "GTE",
            quantity=Decimal("1"), trailing_mode="NONE", status="ARMED",
        )
        session.add(row)
        await session.flush()
        return int(row.id)


class TestProtectiveOrders:
    async def test_create_stop_and_take_profit(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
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

    async def test_create_rejects_trailing_as_deprecated(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        with pytest.raises(service.ProtectiveError) as exc:
            await service.create_protective_order(
                account_id=ca, contract="rb2701", symbol="rb", position_direction="LONG",
                kind="STOP_LOSS", trigger_price=3000, quantity=1, owner_id=aid,
                trailing_mode="TICKS", trail_distance=10,
            )
        assert exc.value.status_code == 422
        assert exc.value.code == "TRAILING_DEPRECATED"

    async def test_create_requires_position(
        self, holding: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        aid, _bid, ca, _cb = await _seed(holding)

        async def _empty(_account_id: int) -> tuple[list[dict[str, Any]], str, str]:
            return [], service.SNAPSHOT_OK, ""

        monkeypatch.setattr(service, "_broker_position_snapshot", _empty)
        with pytest.raises(service.ProtectiveError) as exc:
            await service.create_protective_order(
                account_id=ca, contract="rb2701", symbol="rb", position_direction="LONG",
                kind="STOP_LOSS", trigger_price=3000, quantity=1, owner_id=aid,
            )
        assert exc.value.status_code == 409
        assert exc.value.code == "NO_POSITION"

    async def test_create_fails_closed_when_snapshot_unavailable(
        self, holding: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        aid, _bid, ca, _cb = await _seed(holding)

        async def _missing(_account_id: int) -> tuple[list[dict[str, Any]], str, str]:
            return [], service.SNAPSHOT_STALE, "快照已过期"

        monkeypatch.setattr(service, "_broker_position_snapshot", _missing)
        with pytest.raises(service.ProtectiveError) as exc:
            await service.create_protective_order(
                account_id=ca, contract="rb2701", symbol="rb", position_direction="LONG",
                kind="STOP_LOSS", trigger_price=3000, quantity=1, owner_id=aid,
            )
        assert exc.value.status_code == 404
        assert exc.value.code == "POSITION_UNAVAILABLE"

    async def test_create_rejects_unaligned_tick(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        with pytest.raises(service.ProtectiveError) as exc:
            await service.create_protective_order(
                account_id=ca, contract="rb2701", symbol="rb", position_direction="LONG",
                kind="STOP_LOSS", trigger_price=Decimal("3000.5"), quantity=1, owner_id=aid,
            )
        assert exc.value.status_code == 422
        assert exc.value.code == "PRICE_NOT_ALIGNED_TICK"

    async def test_create_rejects_trigger_out_of_range(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        # 多头止损必须 ≤ 均价−1tick（3099），3100 越界。
        with pytest.raises(service.ProtectiveError) as exc:
            await service.create_protective_order(
                account_id=ca, contract="rb2701", symbol="rb", position_direction="LONG",
                kind="STOP_LOSS", trigger_price=3100, quantity=1, owner_id=aid,
            )
        assert exc.value.code == "TRIGGER_PRICE_OUT_OF_RANGE"
        # 空头止损必须 ≥ 均价+1tick（3151），3150 越界。
        with pytest.raises(service.ProtectiveError) as exc:
            await service.create_protective_order(
                account_id=ca, contract="hc2701", symbol="hc", position_direction="SHORT",
                kind="STOP_LOSS", trigger_price=3150, quantity=1, owner_id=aid,
            )
        assert exc.value.code == "TRIGGER_PRICE_OUT_OF_RANGE"

    async def test_create_accepts_boundary_prices(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        stop = await service.create_protective_order(
            account_id=ca, contract="rb2701", symbol="rb", position_direction="LONG",
            kind="STOP_LOSS", trigger_price=3099, quantity=1, owner_id=aid,
        )
        assert stop["trigger_price"] == "3099"
        short_take = await service.create_protective_order(
            account_id=ca, contract="hc2701", symbol="hc", position_direction="SHORT",
            kind="TAKE_PROFIT", trigger_price=3149, quantity=1, owner_id=aid,
        )
        assert short_take["trigger_price"] == "3149"

    async def test_local_avg_price_merges_all_instances_higher(
        self, holding: Database
    ) -> None:
        """多实例同合约同方向：合并均价 (3100+3200)/2=3150，而非首个实例 3100。"""
        aid, _bid, ca, _cb = await _seed(holding)
        async with holding.session() as session:
            await _seed_fill(
                session, ca, "rb2701", "LONG", "3200",
                instance_id="inst-high", tag="rb2701-LONG-high",
            )
        # 多头止损合法上界 = 3150 - 1 tick = 3149；若只看首个实例(3100) 会拒绝。
        stop = await service.create_protective_order(
            account_id=ca, contract="rb2701", symbol="rb", position_direction="LONG",
            kind="STOP_LOSS", trigger_price=3149, quantity=1, owner_id=aid,
        )
        assert stop["trigger_price"] == "3149"
        # 再高 1 tick 即越界，反证合并均价确为 3150。
        with pytest.raises(service.ProtectiveError) as exc:
            await service.create_protective_order(
                account_id=ca, contract="rb2701", symbol="rb",
                position_direction="LONG", kind="STOP_LOSS",
                trigger_price=3150, quantity=1, owner_id=aid,
            )
        assert exc.value.code == "TRIGGER_PRICE_OUT_OF_RANGE"

    async def test_local_avg_price_merges_all_instances_lower(
        self, holding: Database
    ) -> None:
        """多实例同合约同方向：合并均价 (3150+3050)/2=3100，而非首个实例 3150。"""
        aid, _bid, ca, _cb = await _seed(holding)
        async with holding.session() as session:
            await _seed_fill(
                session, ca, "hc2701", "SHORT", "3050",
                instance_id="inst-low", tag="hc2701-SHORT-low",
            )
        # 空头止损合法下界 = 3100 + 1 tick = 3101；若只看首个实例(3150) 会拒绝。
        stop = await service.create_protective_order(
            account_id=ca, contract="hc2701", symbol="hc", position_direction="SHORT",
            kind="STOP_LOSS", trigger_price=3101, quantity=1, owner_id=aid,
        )
        assert stop["trigger_price"] == "3101"
        with pytest.raises(service.ProtectiveError) as exc:
            await service.create_protective_order(
                account_id=ca, contract="hc2701", symbol="hc",
                position_direction="SHORT", kind="STOP_LOSS",
                trigger_price=3100, quantity=1, owner_id=aid,
            )
        assert exc.value.code == "TRIGGER_PRICE_OUT_OF_RANGE"

    async def test_local_avg_price_uses_coalesce_owner_for_mismatched_trade(
        self, holding: Database
    ) -> None:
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
            assert await service._local_avg_price(
                session, cb, "ru2701", "LONG"
            ) == Decimal("3200")

    async def test_create_derives_symbol_from_contract(self, holding: Database) -> None:
        """symbol 不得由客户端决定：不一致 422，空值从 contract 推导。"""
        aid, _bid, ca, _cb = await _seed(holding)
        with pytest.raises(ValidationError, match="symbol"):
            await service.create_protective_order(
                account_id=ca, contract="rb2701", symbol="au",
                position_direction="LONG", kind="STOP_LOSS",
                trigger_price=3000, quantity=1, owner_id=aid,
            )
        created = await service.create_protective_order(
            account_id=ca, contract="rb2701", symbol="",
            position_direction="LONG", kind="STOP_LOSS",
            trigger_price=3000, quantity=1, owner_id=aid,
        )
        assert created["symbol"] == "rb"
        assert created["contract"] == "rb2701"

    async def test_trailing_stop_only_moves_favorably(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        row_id = await _legacy_trailing_row(holding, aid, ca)
        first = await service.advance_trailing_stop(
            row_id, last_price=Decimal("3020"), tick_size=Decimal("1")
        )
        assert first is not None
        assert Decimal(first["trigger_price"]) == Decimal("3010")
        assert Decimal(first["trail_reference"]) == Decimal("3020")
        second = await service.advance_trailing_stop(
            row_id, last_price=Decimal("3015"), tick_size=Decimal("1")
        )
        assert second is not None
        assert Decimal(second["trigger_price"]) == Decimal("3010")
        third = await service.advance_trailing_stop(
            row_id, last_price=Decimal("3030"), tick_size=Decimal("1")
        )
        assert third is not None
        assert Decimal(third["trigger_price"]) == Decimal("3020")

    async def test_owner_isolated_and_admin_list(self, holding: Database) -> None:
        aid, bid, ca, cb = await _seed(holding)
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

    async def test_list_exposes_latest_p0_risk_per_protective(
        self, holding: Database
    ) -> None:
        """CTP-E：列表只读展示每张保护单最近一条 P0（非 P0 忽略）。"""
        aid, _bid, ca, _cb = await _seed(holding)
        row = await service.create_protective_order(
            account_id=ca, contract="rb2701", symbol="rb", position_direction="LONG",
            kind="STOP_LOSS", trigger_price=3000, quantity=1, owner_id=aid,
        )
        pid = row["protective_id"]
        base = {"protective_id": pid, "account_id": ca, "contract": "rb2701"}
        async with holding.session() as session:
            session.add_all(
                [
                    RiskEvent(
                        rule="PROTECTIVE_QUOTE_UNAVAILABLE",
                        severity="P0",
                        detail={**base, "reason": "CTP/TQ 均无报价"},
                    ),
                    RiskEvent(
                        rule="PROTECTIVE_TD_UNAVAILABLE",
                        severity="P0",
                        detail={**base, "reason": "TD 会话未 Ready"},
                    ),
                    RiskEvent(
                        rule="PROTECTIVE_FALLBACK_REJECTED",
                        severity="P1",
                        detail={**base, "reason": "TQ 过期"},
                    ),
                ]
            )

        items = await service.list_protective_orders(owner_id=aid, is_admin=False)
        assert len(items) == 1
        item = items[0]
        # 按 risk_events.id 取最近一条；P1 不覆盖 P0。
        assert item["last_risk_rule"] == "PROTECTIVE_TD_UNAVAILABLE"
        assert item["last_risk_severity"] == "P0"
        assert item["last_risk_detail"]["reason"] == "TD 会话未 Ready"
        assert item["last_risk_at"] is not None
        # 只读展示不影响状态机。
        assert item["status"] == "ARMED"

    async def test_list_without_p0_risk_returns_null(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        await service.create_protective_order(
            account_id=ca, contract="rb2701", symbol="rb", position_direction="LONG",
            kind="STOP_LOSS", trigger_price=3000, quantity=1, owner_id=aid,
        )
        item = (await service.list_protective_orders(owner_id=aid, is_admin=False))[0]
        assert item["last_risk_rule"] is None
        assert item["last_risk_severity"] is None
        assert item["last_risk_detail"] is None
        assert item["last_risk_at"] is None

    async def test_p0_risk_is_account_isolated(self, holding: Database) -> None:
        """CTP-E：A/B 各自保护单只展示本账号事件；错配 account 的事件忽略。"""
        aid, bid, ca, cb = await _seed(holding)
        async with holding.session() as session:
            await _seed_fill(session, cb, "rb2701", "LONG", "3100", tag="b-risk")
        row_a = await service.create_protective_order(
            account_id=ca, contract="rb2701", symbol="rb", position_direction="LONG",
            kind="STOP_LOSS", trigger_price=3000, quantity=1, owner_id=aid,
        )
        row_b = await service.create_protective_order(
            account_id=cb, contract="rb2701", symbol="rb", position_direction="LONG",
            kind="STOP_LOSS", trigger_price=3000, quantity=1, owner_id=bid,
        )
        async with holding.session() as session:
            session.add_all(
                [
                    RiskEvent(
                        rule="PROTECTIVE_TD_UNAVAILABLE",
                        severity="P0",
                        detail={
                            "protective_id": row_a["protective_id"],
                            "account_id": ca,
                            "contract": "rb2701",
                            "reason": "A TD 不可用",
                        },
                    ),
                    RiskEvent(
                        rule="PROTECTIVE_QUOTE_UNAVAILABLE",
                        severity="P0",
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
                        severity="P0",
                        detail={
                            "protective_id": row_a["protective_id"],
                            "account_id": cb,
                            "contract": "rb2701",
                            "reason": "错配账号",
                        },
                    ),
                ]
            )

        a_items = await service.list_protective_orders(
            owner_id=aid, is_admin=False
        )
        b_items = await service.list_protective_orders(
            owner_id=bid, is_admin=False
        )
        assert [item["protective_id"] for item in a_items] == [
            row_a["protective_id"]
        ]
        assert [item["protective_id"] for item in b_items] == [
            row_b["protective_id"]
        ]
        assert a_items[0]["last_risk_detail"]["reason"] == "A TD 不可用"
        assert b_items[0]["last_risk_detail"]["reason"] == "B 行情不可用"
        admin_ca = await service.list_protective_orders(
            owner_id=999, is_admin=True, account_id=ca
        )
        assert [item["protective_id"] for item in admin_ca] == [
            row_a["protective_id"]
        ]

    async def test_update_and_cancel_only_armed(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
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
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_protective_order(
                row["id"], owner_id=aid, trigger_price=3020
            )
        assert exc.value.status_code == 409
        assert exc.value.code == "PROTECTIVE_NOT_ARMED"
        with pytest.raises(ValidationError, match="不能撤销"):
            await service.cancel_protective_order(row["id"], owner_id=aid)
        async with holding.session() as session:
            db_row = await session.get(ProtectiveOrder, row["id"])
            assert db_row is not None and db_row.status == "CANCELLED"
            assert db_row.trigger_price == Decimal("3010")

    async def test_update_failure_keeps_old_price(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        row = await service.create_protective_order(
            account_id=ca, contract="rb2701", symbol="rb", position_direction="LONG",
            kind="STOP_LOSS", trigger_price=3000, quantity=1, owner_id=aid,
        )
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_protective_order(
                row["id"], owner_id=aid, trigger_price=3100
            )
        assert exc.value.code == "TRIGGER_PRICE_OUT_OF_RANGE"
        async with holding.session() as session:
            db_row = await session.get(ProtectiveOrder, row["id"])
            assert db_row is not None
            assert db_row.trigger_price == Decimal("3000")

    async def test_update_rejects_trailing_request(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        row = await service.create_protective_order(
            account_id=ca, contract="rb2701", symbol="rb", position_direction="LONG",
            kind="STOP_LOSS", trigger_price=3000, quantity=1, owner_id=aid,
        )
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_protective_order(
                row["id"], owner_id=aid, trigger_price=2990,
                trailing_mode="TICKS", trail_distance=10,
            )
        assert exc.value.code == "TRAILING_DEPRECATED"

    async def test_strategy_managed_row_rejects_manual_update(
        self, holding: Database
    ) -> None:
        """C08：策略维护单（instance_id 非空）人工改价 409，且无副作用/审计。"""
        aid, _bid, ca, _cb = await _seed(holding)
        row_id = await _strategy_row(holding, aid, ca)
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_protective_order(
                row_id, owner_id=aid, trigger_price=3010, actor="po-a"
            )
        assert exc.value.status_code == 409
        assert exc.value.code == "PROTECTIVE_STRATEGY_MANAGED"
        assert exc.value.context == {
            "instance_ids": ["strat-rb-1"],
            "protective_id": "po-strategy-1",
        }
        async with holding.session() as session:
            db_row = await session.get(ProtectiveOrder, row_id)
            assert db_row is not None
            assert db_row.trigger_price == Decimal("3000")
            actions = (await session.execute(select(AuditLog.action))).scalars().all()
        assert "protective.update" not in actions

    async def test_strategy_managed_internal_path_can_update(
        self, holding: Database
    ) -> None:
        """内部策略更新路径显式 allow_strategy_managed=True 才可改价。"""
        aid, _bid, ca, _cb = await _seed(holding)
        row_id = await _strategy_row(holding, aid, ca)
        updated = await service.update_protective_order(
            row_id,
            owner_id=aid,
            trigger_price=3010,
            allow_strategy_managed=True,
            actor="strategy_core",
        )
        assert updated["trigger_price"] == "3010"
        assert updated["instance_id"] == "strat-rb-1"

    async def test_legacy_trailing_row_is_readonly(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        row_id = await _legacy_trailing_row(holding, aid, ca)
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_protective_order(
                row_id, owner_id=aid, trigger_price=2990
            )
        assert exc.value.status_code == 409
        assert exc.value.code == "TRAILING_LEGACY_READONLY"
        # 仍可撤销
        cancelled = await service.cancel_protective_order(row_id, owner_id=aid)
        assert cancelled["status"] == "CANCELLED"


async def _create_list_row(
    *,
    owner_id: int,
    account_id: int,
    kind: str,
    contract: str,
    direction: str,
    price: str,
    oco_group: str | None = None,
) -> dict[str, Any]:
    """F-116/F-117 列表用例建单辅助；symbol 由 contract 推导。"""
    return await service.create_protective_order(
        account_id=account_id,
        contract=contract,
        symbol="",
        position_direction=direction,
        kind=kind,
        trigger_price=Decimal(price),
        quantity=1,
        owner_id=owner_id,
        oco_group=oco_group,
    )


async def _seed_filter_rows(
    holding: Database,
) -> tuple[int, int, int, int, dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    """rb 多单止损/止盈（止盈入 OCO 组）+ hc 空单止损/止盈。"""
    aid, bid, ca, cb = await _seed(holding)
    stop = await _create_list_row(
        owner_id=aid, account_id=ca, kind="STOP_LOSS",
        contract="rb2701", direction="LONG", price="3000",
    )
    take = await _create_list_row(
        owner_id=aid, account_id=ca, kind="TAKE_PROFIT",
        contract="rb2701", direction="LONG", price="3200", oco_group="oco-filter",
    )
    hc_stop = await _create_list_row(
        owner_id=aid, account_id=ca, kind="STOP_LOSS",
        contract="hc2701", direction="SHORT", price="3200",
    )
    hc_take = await _create_list_row(
        owner_id=aid, account_id=ca, kind="TAKE_PROFIT",
        contract="hc2701", direction="SHORT", price="3100",
    )
    return aid, bid, ca, cb, stop, take, hc_stop, hc_take


class TestProtectiveOrderListFilters:
    """F-116/F-117：kind/oco_group 服务端 SQL 过滤，与 owner/account/status 同链路。"""

    async def test_list_filters_by_kind(self, holding: Database) -> None:
        aid, _bid, _ca, _cb, stop, take, hc_stop, hc_take = (
            await _seed_filter_rows(holding)
        )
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
        aid, _bid, _ca, _cb, _stop, take, _hc_stop, _hc_take = (
            await _seed_filter_rows(holding)
        )
        grouped = await service.list_protective_orders(
            owner_id=aid, oco_group="oco-filter"
        )
        assert [row["protective_id"] for row in grouped] == [take["protective_id"]]
        assert grouped[0]["oco_group"] == "oco-filter"
        missing = await service.list_protective_orders(
            owner_id=aid, oco_group="oco-missing"
        )
        assert missing == []

    async def test_list_combines_kind_and_status(self, holding: Database) -> None:
        aid, _bid, _ca, _cb, stop, _take, hc_stop, _hc_take = (
            await _seed_filter_rows(holding)
        )
        async with holding.session() as session:
            row = await session.get(ProtectiveOrder, stop["id"])
            assert row is not None
            row.status = "CANCELLED"
        armed = await service.list_protective_orders(
            owner_id=aid, kind="STOP_LOSS", status="ARMED"
        )
        assert [row["protective_id"] for row in armed] == [hc_stop["protective_id"]]
        cancelled = await service.list_protective_orders(
            owner_id=aid, kind="STOP_LOSS", status="CANCELLED"
        )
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
        admin_all = await service.list_protective_orders(
            owner_id=999, is_admin=True, kind="TAKE_PROFIT"
        )
        assert len(admin_all) == 2
        assert {row["owner_id"] for row in admin_all} == {aid}

    async def test_list_filters_keep_admin_account_filter(self, holding: Database) -> None:
        _aid, bid, ca, cb, stop, _take, hc_stop, _hc_take = (
            await _seed_filter_rows(holding)
        )
        async with holding.session() as session:
            await _seed_fill(session, cb, "rb2701", "LONG", "3100", tag="b-filter")
        b_stop = await _create_list_row(
            owner_id=bid, account_id=cb, kind="STOP_LOSS",
            contract="rb2701", direction="LONG", price="3000",
        )
        items = await service.list_protective_orders(
            owner_id=999, is_admin=True, account_id=ca, kind="STOP_LOSS"
        )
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
