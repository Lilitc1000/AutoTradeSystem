"""保护单服务：表/状态机/owner 隔离 + 契约 §8.1.6 校验。

契约 §8.1.6：
- 建单/改价前必须确认账号合约方向持仓（柜台快照优先，快照不可用 fail-closed）；
- 触发价按 tick_size 对齐、相对持仓均价边界校验；
- 新请求 trailing 一律 422；旧 trailing 行只读/可撤/不可编辑（不迁移）。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from futures_trading.common.errors import ValidationError
from futures_trading.common.risk_severity import RiskSeverity
from futures_trading.common.security import hash_password
from futures_trading.trading.application.risk_protection import (
    create as protective_create,
)
from futures_trading.trading.application.risk_protection import order_service as service
from futures_trading.trading.application.risk_protection import (
    quantity_sync as protective_quantity_sync,
)
from futures_trading.trading.application.risk_protection import (
    query as protective_query,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    Order,
    ProtectiveOrder,
    RiskEvent,
    RollPlan,
    Trade,
    TradeAccount,
    WebUser,
)
from tests.support.protective import patch_protective_database

pytestmark = pytest.mark.asyncio

# 持仓均价：rb2701 多头 3100、空头 3150（tick_size=1）。
LONG_AVG = Decimal("3100")
SHORT_AVG = Decimal("3150")


@pytest.fixture
async def protective_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    patch_protective_database(monkeypatch, db)
    return db


def _broker_rows() -> list[dict[str, Any]]:
    return [
        {"InstrumentID": "rb2701", "PosiDirection": "2", "Position": "1"},
        {"InstrumentID": "hc2701", "PosiDirection": "3", "Position": "1"},
    ]


@pytest.fixture
async def holding(protective_db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    """默认：柜台快照可用且有双向持仓（各测试可再覆盖快照状态）。"""

    async def _snapshot(_account_id: int) -> tuple[list[dict[str, Any]], str, str]:
        return _broker_rows(), service.SNAPSHOT_OK, ""

    monkeypatch.setattr(protective_query, "_broker_position_snapshot", _snapshot)
    return protective_db


async def _seed(db: Database) -> tuple[int, int, int, int]:
    async with db.session() as session:
        a = WebUser(username="po-a", password_hash=hash_password("password8"), role="user")
        b = WebUser(username="po-b", password_hash=hash_password("password8"), role="user")
        session.add_all([a, b])
        await session.flush()
        ca = TradeAccount(
            owner_id=a.id,
            name="A",
            broker_id="9999",
            user_id="po-a",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://a",
            trade_front="tcp://a",
        )
        cb = TradeAccount(
            owner_id=b.id,
            name="B",
            broker_id="9999",
            user_id="po-b",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://b",
            trade_front="tcp://b",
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
    quantity: str = "1",
    instance_id: str = "manual",
    tag: str | None = None,
) -> str:
    """写入一笔开仓成交并返回父订单号；tag 保持同合约同方向多实例号唯一。"""
    symbol = "".join(ch for ch in contract if not ch.isdigit())
    unique = tag or f"{contract}-{direction}"
    order = Order(
        order_id=f"po-open-{unique}",
        idempotency_key=f"po-open-{unique}",
        account_id=account_id,
        instance_id=instance_id,
        contract=contract,
        symbol=symbol,
        direction=direction,
        offset="OPEN",
        quantity=Decimal(quantity),
        price_type="LIMIT",
        limit_price=Decimal(price),
        status="FILLED",
        filled_quantity=Decimal(quantity),
    )
    session.add(order)
    await session.flush()
    session.add(
        Trade(
            order_pk=order.id,
            account_id=account_id,
            quantity=Decimal(quantity),
            price=Decimal(price),
            trade_id=f"PO-{unique}",
            ts=datetime(2026, 11, 9, tzinfo=UTC),
        )
    )
    await session.flush()
    return order.order_id


async def _legacy_trailing_row(db: Database, owner_id: int, account_id: int) -> int:
    """直接插入旧 trailing 行（历史数据可读可撤，不迁移）。"""
    async with db.session() as session:
        row = ProtectiveOrder(
            protective_id="po-legacy-trail",
            owner_id=owner_id,
            account_id=account_id,
            contract="rb2701",
            symbol="rb",
            position_direction="LONG",
            kind="STOP_LOSS",
            trigger_price=Decimal("3000"),
            trigger_when="LTE",
            quantity=Decimal("1"),
            trailing_mode="TICKS",
            trail_distance=Decimal("10"),
            status="ARMED",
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
    quantity: str = "1",
    parent_order_id: str | None = None,
    oco_group: str | None = None,
    trailing_mode: str = "NONE",
) -> int:
    """直接插入策略维护的保护单（``instance_id`` 非空）。"""
    async with db.session() as session:
        row = ProtectiveOrder(
            protective_id=protective_id,
            owner_id=owner_id,
            account_id=account_id,
            instance_id=instance_id,
            parent_order_id=parent_order_id,
            contract="rb2701",
            symbol="rb",
            position_direction="LONG",
            kind=kind,
            trigger_price=Decimal(trigger_price),
            trigger_when="LTE" if kind == "STOP_LOSS" else "GTE",
            quantity=Decimal(quantity),
            trailing_mode=trailing_mode,
            trail_distance=Decimal("10") if trailing_mode != "NONE" else None,
            oco_group=oco_group,
            status="ARMED",
        )
        session.add(row)
        await session.flush()
        return int(row.id)


async def _seed_quantity_protective(
    db: Database,
    owner_id: int,
    account_id: int,
    *,
    protective_id: str,
    contract: str = "rb2701",
    direction: str = "LONG",
    quantity: str = "2",
    kind: str = "STOP_LOSS",
    oco_group: str | None = None,
    instance_id: str | None = None,
    roll_plan_id: str | None = None,
    status: str = "ARMED",
    trigger_price: str = "3000",
    created_at: datetime | None = None,
    updated_at: datetime | None = None,
) -> str:
    old = datetime(2026, 11, 9, tzinfo=UTC)
    created = created_at or old
    async with db.session() as session:
        session.add(
            ProtectiveOrder(
                protective_id=protective_id,
                owner_id=owner_id,
                account_id=account_id,
                instance_id=instance_id,
                contract=contract,
                symbol="".join(ch for ch in contract if not ch.isdigit()),
                position_direction=direction,
                kind=kind,
                trigger_price=Decimal(trigger_price),
                trigger_when="LTE" if kind == "STOP_LOSS" else "GTE",
                quantity=Decimal(quantity),
                oco_group=oco_group,
                status=status,
                roll_plan_id=roll_plan_id,
                created_by="manual",
                created_at=created,
                updated_at=updated_at or created,
            )
        )
        await session.flush()
    return protective_id


async def _quantity_row(db: Database, protective_id: str) -> ProtectiveOrder:
    async with db.session() as session:
        return (
            await session.execute(select(ProtectiveOrder).where(ProtectiveOrder.protective_id == protective_id))
        ).scalar_one()


async def _quantity_audits(db: Database) -> list[dict[str, Any]]:
    async with db.session() as session:
        rows = (
            await session.execute(
                select(AuditLog).where(AuditLog.action == service.AUDIT_PROTECTIVE_QUANTITY_SYNC).order_by(AuditLog.id)
            )
        ).scalars()
        return [dict(row.detail) for row in rows]


async def _sync_quantities(
    db: Database,
    account_id: int,
    scope_totals: dict[tuple[str, str], Decimal],
    **kwargs: Any,
) -> dict[str, list[dict[str, Any]]]:
    now = datetime.now(UTC)
    async with db.session() as session:
        return await service.sync_armed_protective_quantities(
            session,
            account_id=account_id,
            scope_totals=scope_totals,
            source=service.AUTO_CANCEL_SOURCE_FILL_SNAPSHOT,
            now=now,
            snapshot_at=now,
            **kwargs,
        )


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

    async def test_update_and_cancel_only_armed(self, holding: Database) -> None:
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
        updated = await service.update_protective_order(row["id"], owner_id=aid, trigger_price=3010, quantity=2)
        assert updated["trigger_price"] == "3010"
        assert updated["quantity"] == "2"
        cancelled = await service.cancel_protective_order(row["id"], owner_id=aid)
        assert cancelled["status"] == "CANCELLED"
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_protective_order(row["id"], owner_id=aid, trigger_price=3020)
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
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            position_direction="LONG",
            kind="STOP_LOSS",
            trigger_price=3000,
            quantity=1,
            owner_id=aid,
        )
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_protective_order(row["id"], owner_id=aid, trigger_price=3100)
        assert exc.value.code == "TRIGGER_PRICE_OUT_OF_RANGE"
        async with holding.session() as session:
            db_row = await session.get(ProtectiveOrder, row["id"])
            assert db_row is not None
            assert db_row.trigger_price == Decimal("3000")

    async def test_update_rejects_trailing_request(self, holding: Database) -> None:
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
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_protective_order(
                row["id"],
                owner_id=aid,
                trigger_price=2990,
                trailing_mode="TICKS",
                trail_distance=10,
            )
        assert exc.value.code == "TRAILING_DEPRECATED"

    async def test_strategy_managed_row_rejects_manual_update(self, holding: Database) -> None:
        """C08：策略维护单（instance_id 非空）人工改价 409，且无副作用/审计。"""
        aid, _bid, ca, _cb = await _seed(holding)
        row_id = await _strategy_row(holding, aid, ca)
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_protective_order(row_id, owner_id=aid, trigger_price=3010, actor="po-a")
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

    async def test_strategy_update_own_armed_leg_succeeds_and_audits(self, holding: Database) -> None:
        """R-08：策略可更新本实例 ARMED 单腿，审计带 source=strategy/before/after。"""
        aid, _bid, ca, _cb = await _seed(holding)
        row_id = await _strategy_row(holding, aid, ca, trigger_price="3000")
        updated = await service.update_strategy_protective_order(
            instance_id="strat-rb-1",
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            kind="STOP_LOSS",
            trigger_price=Decimal("3010"),
            reason="tighten",
        )
        assert updated["id"] == row_id
        assert updated["trigger_price"] == "3010"
        assert updated["instance_id"] == "strat-rb-1"
        assert updated["changed"] is True
        async with holding.session() as session:
            row = await session.get(ProtectiveOrder, row_id)
            assert row is not None and row.trigger_price == Decimal("3010")
            audit = (await session.execute(select(AuditLog).where(AuditLog.action == "protective.update"))).scalar_one()
            assert audit.actor == "strat-rb-1"
            assert audit.detail["source"] == "strategy"
            assert audit.detail["protective_id"] == "po-strategy-1"
            assert Decimal(audit.detail["before_trigger_price"]) == Decimal("3000")
            assert Decimal(audit.detail["after_trigger_price"]) == Decimal("3010")
            assert audit.detail["changed"] is True
            risks = (await session.execute(select(RiskEvent))).scalars().all()
        assert risks == []

    async def test_strategy_update_same_value_is_idempotent_with_changed_false(self, holding: Database) -> None:
        """Q5：同值更新成功、changed=false、写审计但不写 RiskEvent。"""
        aid, _bid, ca, _cb = await _seed(holding)
        row_id = await _strategy_row(holding, aid, ca, trigger_price="3000")
        async with holding.session() as session:
            before = await session.get(ProtectiveOrder, row_id)
            assert before is not None
            before_updated_at = before.updated_at
        updated = await service.update_strategy_protective_order(
            instance_id="strat-rb-1",
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            kind="STOP_LOSS",
            trigger_price=Decimal("3000"),
        )
        assert updated["changed"] is False
        async with holding.session() as session:
            row = await session.get(ProtectiveOrder, row_id)
            assert row is not None
            assert row.trigger_price == Decimal("3000")
            assert row.updated_at == before_updated_at
            audit = (await session.execute(select(AuditLog).where(AuditLog.action == "protective.update"))).scalar_one()
            assert audit.detail["changed"] is False
            risks = (await session.execute(select(RiskEvent))).scalars().all()
        assert risks == []

    async def test_strategy_update_other_instance_or_account_is_404(self, holding: Database) -> None:
        """INV-B4-02：他人/非自身实例按 0 张处理，不泄露存在性。"""
        aid, _bid, ca, cb = await _seed(holding)
        row_id = await _strategy_row(holding, aid, ca, trigger_price="3000")
        for kwargs in (
            {
                "instance_id": "other-instance",
                "account_id": ca,
            },
            {
                "instance_id": "strat-rb-1",
                "account_id": cb,
            },
        ):
            with pytest.raises(service.ProtectiveError) as exc:
                await service.update_strategy_protective_order(
                    contract="rb2701",
                    symbol="rb",
                    kind="STOP_LOSS",
                    trigger_price=Decimal("3010"),
                    **kwargs,
                )
            assert exc.value.status_code == 404
            assert exc.value.code == "PROTECTIVE_STRATEGY_UPDATE_NOT_FOUND"
        async with holding.session() as session:
            row = await session.get(ProtectiveOrder, row_id)
            assert row is not None and row.trigger_price == Decimal("3000")
            actions = (await session.execute(select(AuditLog.action))).scalars().all()
        assert "protective.update" not in actions

    async def test_strategy_update_ambiguous_is_409_and_keeps_both(self, holding: Database) -> None:
        """INV-B4-04：同实例同品种同 kind 多张不自动选，整体拒绝。"""
        aid, _bid, ca, _cb = await _seed(holding)
        first = await _strategy_row(holding, aid, ca, protective_id="po-strategy-1", trigger_price="3000")
        second = await _strategy_row(holding, aid, ca, protective_id="po-strategy-2", trigger_price="2990")
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_strategy_protective_order(
                instance_id="strat-rb-1",
                account_id=ca,
                contract="rb2701",
                symbol="rb",
                kind="STOP_LOSS",
                trigger_price=Decimal("3010"),
            )
        assert exc.value.status_code == 409
        assert exc.value.code == "PROTECTIVE_STRATEGY_UPDATE_AMBIGUOUS"
        async with holding.session() as session:
            rows = {
                int(row.id): row.trigger_price
                for row in (
                    await session.execute(select(ProtectiveOrder).where(ProtectiveOrder.id.in_([first, second])))
                ).scalars()
            }
            assert rows == {first: Decimal("3000"), second: Decimal("2990")}
            actions = (await session.execute(select(AuditLog.action))).scalars().all()
        assert "protective.update" not in actions

    async def test_strategy_update_ignores_historical_terminal_rows(self, holding: Database) -> None:
        """P0：同键 1 张 ARMED + N 张历史终态时仍可唯一更新 ARMED 行。"""
        aid, _bid, ca, _cb = await _seed(holding)
        armed = await _strategy_row(
            holding,
            aid,
            ca,
            protective_id="po-strategy-armed",
            trigger_price="3000",
        )
        cancelled = await _strategy_row(
            holding,
            aid,
            ca,
            protective_id="po-strategy-cancelled",
            trigger_price="2900",
        )
        filled = await _strategy_row(
            holding,
            aid,
            ca,
            protective_id="po-strategy-filled",
            trigger_price="2800",
        )
        async with holding.session() as session:
            cancelled_row = await session.get(ProtectiveOrder, cancelled)
            filled_row = await session.get(ProtectiveOrder, filled)
            assert cancelled_row is not None and filled_row is not None
            cancelled_row.status = "CANCELLED"
            filled_row.status = "FILLED"
        updated = await service.update_strategy_protective_order(
            instance_id="strat-rb-1",
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            kind="STOP_LOSS",
            trigger_price=Decimal("3010"),
        )
        assert updated["id"] == armed
        assert updated["trigger_price"] == "3010"
        async with holding.session() as session:
            armed_row = await session.get(ProtectiveOrder, armed)
            cancelled_row = await session.get(ProtectiveOrder, cancelled)
            filled_row = await session.get(ProtectiveOrder, filled)
            assert armed_row is not None and armed_row.trigger_price == Decimal("3010")
            assert cancelled_row is not None
            assert cancelled_row.status == "CANCELLED"
            assert cancelled_row.trigger_price == Decimal("2900")
            assert filled_row is not None
            assert filled_row.status == "FILLED"
            assert filled_row.trigger_price == Decimal("2800")

    async def test_strategy_update_history_only_rows_is_not_armed_with_status(self, holding: Database) -> None:
        """P0：同键只剩历史终态时按 NOT_ARMED 拒绝并回传本实例状态。"""
        aid, _bid, ca, _cb = await _seed(holding)
        first = await _strategy_row(holding, aid, ca, protective_id="po-strategy-cancelled")
        second = await _strategy_row(holding, aid, ca, protective_id="po-strategy-filled")
        async with holding.session() as session:
            first_row = await session.get(ProtectiveOrder, first)
            second_row = await session.get(ProtectiveOrder, second)
            assert first_row is not None and second_row is not None
            first_row.status = "CANCELLED"
            second_row.status = "FILLED"
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_strategy_protective_order(
                instance_id="strat-rb-1",
                account_id=ca,
                contract="rb2701",
                symbol="rb",
                kind="STOP_LOSS",
                trigger_price=Decimal("3010"),
            )
        assert exc.value.status_code == 409
        assert exc.value.code == "PROTECTIVE_NOT_ARMED"
        assert exc.value.context["statuses"] == ["CANCELLED", "FILLED"]

    async def test_strategy_update_rejects_non_armed_and_trailing(self, holding: Database) -> None:
        """INV-B4-03：非 ARMED / 旧 trailing 一律 409，DB 不变。"""
        aid, _bid, ca, _cb = await _seed(holding)
        cancelled = await _strategy_row(holding, aid, ca, protective_id="po-strategy-cancelled")
        trailing = await _strategy_row(
            holding,
            aid,
            ca,
            protective_id="po-strategy-trailing",
            kind="TAKE_PROFIT",
            trigger_price="3200",
            trailing_mode="TICKS",
        )
        async with holding.session() as session:
            row = await session.get(ProtectiveOrder, cancelled)
            assert row is not None
            row.status = "CANCELLED"
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_strategy_protective_order(
                instance_id="strat-rb-1",
                account_id=ca,
                contract="rb2701",
                symbol="rb",
                kind="STOP_LOSS",
                trigger_price=Decimal("3010"),
            )
        assert exc.value.status_code == 409
        assert exc.value.code == "PROTECTIVE_NOT_ARMED"
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_strategy_protective_order(
                instance_id="strat-rb-1",
                account_id=ca,
                contract="rb2701",
                symbol="rb",
                kind="TAKE_PROFIT",
                trigger_price=Decimal("3190"),
            )
        assert exc.value.status_code == 409
        assert exc.value.code == "TRAILING_LEGACY_READONLY"
        async with holding.session() as session:
            row = await session.get(ProtectiveOrder, trailing)
            assert row is not None and row.trigger_price == Decimal("3200")

    async def test_strategy_quantity_update_is_bounded_by_parent_remaining(self, holding: Database) -> None:
        """INV-B4-05：数量必须 ≤ 父单剩余；无父单时只允许价格更新。"""
        aid, _bid, ca, _cb = await _seed(holding)
        async with holding.session() as session:
            parent_order_id = await _seed_fill(
                session,
                ca,
                "rb2701",
                "LONG",
                "3100",
                quantity="2",
                tag="strategy-parent",
            )
        row_id = await _strategy_row(
            holding,
            aid,
            ca,
            parent_order_id=parent_order_id,
            quantity="1",
        )
        updated = await service.update_strategy_protective_order(
            instance_id="strat-rb-1",
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            kind="STOP_LOSS",
            quantity=Decimal("2"),
        )
        assert updated["quantity"] == "2"
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_strategy_protective_order(
                instance_id="strat-rb-1",
                account_id=ca,
                contract="rb2701",
                symbol="rb",
                kind="STOP_LOSS",
                quantity=Decimal("3"),
            )
        assert exc.value.status_code == 409
        assert exc.value.code == "PROTECTIVE_QUANTITY_EXCEEDS_REMAINING"
        async with holding.session() as session:
            row = await session.get(ProtectiveOrder, row_id)
            assert row is not None and row.quantity == Decimal("2")

    async def test_strategy_quantity_without_parent_is_rejected_but_price_succeeds(self, holding: Database) -> None:
        """无法可信计算剩余量时拒绝数量更新；单独价格更新仍合法。"""
        aid, _bid, ca, _cb = await _seed(holding)
        await _strategy_row(holding, aid, ca, trigger_price="3000")
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_strategy_protective_order(
                instance_id="strat-rb-1",
                account_id=ca,
                contract="rb2701",
                symbol="rb",
                kind="STOP_LOSS",
                quantity=Decimal("1"),
            )
        assert exc.value.status_code == 409
        assert exc.value.code == "PROTECTIVE_QUANTITY_UNAVAILABLE"
        updated = await service.update_strategy_protective_order(
            instance_id="strat-rb-1",
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            kind="STOP_LOSS",
            trigger_price=Decimal("2990"),
        )
        assert updated["trigger_price"] == "2990"
        assert updated["changed"] is True

    async def test_strategy_rejection_risk_event_is_throttled(self, holding: Database) -> None:
        """Q6：同 (instance, reason, symbol, kind) 60s 内只写一条 RiskEvent。"""
        _aid, _bid, ca, _cb = await _seed(holding)
        kwargs = {
            "instance_id": "strat-rb-1",
            "account_id": ca,
            "reason_code": "PROTECTIVE_STRATEGY_UPDATE_NOT_FOUND",
            "symbol": "rb",
            "kind": "STOP_LOSS",
            "contract": "rb2701",
        }
        await service.record_strategy_protective_update_rejection(**kwargs)
        await service.record_strategy_protective_update_rejection(**kwargs)
        async with holding.session() as session:
            risks = (await session.execute(select(RiskEvent))).scalars().all()
        assert len(risks) == 1
        assert risks[0].rule == "PROTECTIVE_STRATEGY_UPDATE"
        assert risks[0].severity == RiskSeverity.HIGH
        assert risks[0].detail["reason_code"] == kwargs["reason_code"]
        assert risks[0].detail["account_id"] == ca

        other = dict(kwargs, reason_code="PROTECTIVE_QUANTITY_EXCEEDS_REMAINING")
        await service.record_strategy_protective_update_rejection(**other)
        async with holding.session() as session:
            assert len((await session.execute(select(RiskEvent))).scalars().all()) == 2

    async def test_strategy_single_leg_update_does_not_touch_oco_sibling(self, holding: Database) -> None:
        """Q4/INV-B4-08：策略只改目标腿，兄弟腿与 oco_group 保持不变。"""
        aid, _bid, ca, _cb = await _seed(holding)
        stop_id = await _strategy_row(
            holding,
            aid,
            ca,
            protective_id="po-strategy-stop",
            kind="STOP_LOSS",
            trigger_price="3000",
            oco_group="oco-strategy",
        )
        take_id = await _strategy_row(
            holding,
            aid,
            ca,
            protective_id="po-strategy-take",
            kind="TAKE_PROFIT",
            trigger_price="3200",
            oco_group="oco-strategy",
        )
        updated = await service.update_strategy_protective_order(
            instance_id="strat-rb-1",
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            kind="STOP_LOSS",
            trigger_price=Decimal("3010"),
        )
        assert updated["id"] == stop_id
        async with holding.session() as session:
            stop = await session.get(ProtectiveOrder, stop_id)
            take = await session.get(ProtectiveOrder, take_id)
            assert stop is not None and stop.trigger_price == Decimal("3010")
            assert stop.oco_group == "oco-strategy"
            assert take is not None and take.trigger_price == Decimal("3200")
            assert take.oco_group == "oco-strategy"
            actions = (await session.execute(select(AuditLog.action))).scalars().all()
        assert actions.count("protective.update") == 1
        assert "protective.oco.update" not in actions

    async def test_legacy_trailing_row_is_readonly(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        row_id = await _legacy_trailing_row(holding, aid, ca)
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_protective_order(row_id, owner_id=aid, trigger_price=2990)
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
        owner_id=aid,
        account_id=ca,
        kind="STOP_LOSS",
        contract="rb2701",
        direction="LONG",
        price="3000",
    )
    take = await _create_list_row(
        owner_id=aid,
        account_id=ca,
        kind="TAKE_PROFIT",
        contract="rb2701",
        direction="LONG",
        price="3200",
        oco_group="oco-filter",
    )
    hc_stop = await _create_list_row(
        owner_id=aid,
        account_id=ca,
        kind="STOP_LOSS",
        contract="hc2701",
        direction="SHORT",
        price="3200",
    )
    hc_take = await _create_list_row(
        owner_id=aid,
        account_id=ca,
        kind="TAKE_PROFIT",
        contract="hc2701",
        direction="SHORT",
        price="3100",
    )
    return aid, bid, ca, cb, stop, take, hc_stop, hc_take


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


class TestQuantitySync:
    """B-020：部分平仓后保护单数量单调缩量（helper 层）。"""

    @pytest.fixture(autouse=True)
    def _no_quantity_markers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """默认无成交扩量标记，避免单测依赖真实 Redis；标记用例外层覆盖。"""

        async def _no_marker(_ids: Any) -> dict[str, bool]:
            return {}

        monkeypatch.setattr(protective_quantity_sync, "_read_quantity_expanded_markers", _no_marker)

    async def test_manual_quantity_sync_shrinks_and_keeps_price_status(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        pid = await _seed_quantity_protective(holding, aid, ca, protective_id="po-sync-manual", quantity="2")

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("1")})

        assert [item["protective_id"] for item in result["updated"]] == [pid]
        row = await _quantity_row(holding, pid)
        assert row.quantity == Decimal("1")
        assert row.trigger_price == Decimal("3000")
        assert row.status == "ARMED"

    async def test_quantity_sync_never_increases(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        pid = await _seed_quantity_protective(holding, aid, ca, protective_id="po-sync-no-increase", quantity="2")

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("5")})

        assert result["updated"] == []
        assert (await _quantity_row(holding, pid)).quantity == Decimal("2")
        assert await _quantity_audits(holding) == []

    async def test_quantity_sync_skips_rows_within_new_order_grace(self, holding: Database) -> None:
        """刚创建（created_at=now）的 ARMED 不得被旧快照缩量（B-020 P1）。"""
        aid, _bid, ca, _cb = await _seed(holding)
        pid = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-grace",
            quantity="3",
            created_at=datetime.now(UTC),
        )

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("1")})

        assert result["updated"] == []
        assert [item["protective_id"] for item in result["skipped"]] == [pid]
        assert result["skipped"][0]["reason"] == service.QUANTITY_SYNC_SKIP_NEW_ORDER_GRACE
        assert (await _quantity_row(holding, pid)).quantity == Decimal("3")
        assert await _quantity_audits(holding) == []

    async def test_quantity_sync_shrinks_after_created_at_grace_expired(self, holding: Database) -> None:
        """标记不存在且 created_at 已超宽限 → 正常缩到剩余持仓。"""
        aid, _bid, ca, _cb = await _seed(holding)
        expired = datetime.now(UTC) - timedelta(seconds=service.PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS + 60)
        pid = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-grace-expired",
            quantity="3",
            created_at=expired,
            updated_at=expired,
        )

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("1")})

        assert [item["protective_id"] for item in result["updated"]] == [pid]
        assert (await _quantity_row(holding, pid)).quantity == Decimal("1")

    async def test_quantity_sync_grace_covers_new_created_at(self, holding: Database) -> None:
        """刚创建（created_at=now）即使 updated_at 旧也不缩。"""
        aid, _bid, ca, _cb = await _seed(holding)
        old = datetime(2026, 11, 9, tzinfo=UTC)
        pid = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-grace-created",
            quantity="3",
            created_at=datetime.now(UTC),
            updated_at=old,
        )

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("1")})

        assert result["updated"] == []
        assert [item["protective_id"] for item in result["skipped"]] == [pid]
        assert (await _quantity_row(holding, pid)).quantity == Decimal("3")

    async def test_quantity_sync_ignores_updated_at_refresh_without_marker(self, holding: Database) -> None:
        """trailing/策略高频改价刷新 updated_at 但无扩量标记 → 仍正常缩量。"""
        aid, _bid, ca, _cb = await _seed(holding)
        old = datetime(2026, 11, 9, tzinfo=UTC)
        pid = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-updated-no-marker",
            quantity="3",
            created_at=old,
            updated_at=datetime.now(UTC),
        )

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("1")})

        assert [item["protective_id"] for item in result["updated"]] == [pid]
        assert (await _quantity_row(holding, pid)).quantity == Decimal("1")

    async def test_quantity_sync_skips_row_with_quantity_expanded_marker(
        self, holding: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """成交扩量写下的标记未过期 → 不缩（即使 created_at 已超宽限）。"""

        async def _marked(ids: Any) -> dict[str, bool]:
            return {pid: True for pid in ids}

        monkeypatch.setattr(protective_quantity_sync, "_read_quantity_expanded_markers", _marked)
        aid, _bid, ca, _cb = await _seed(holding)
        old = datetime(2026, 11, 9, tzinfo=UTC)
        pid = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-marker-present",
            quantity="3",
            created_at=old,
        )

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("1")})

        assert result["updated"] == []
        assert [item["protective_id"] for item in result["skipped"]] == [pid]
        assert result["skipped"][0]["reason"] == service.QUANTITY_SYNC_SKIP_NEW_ORDER_GRACE
        assert (await _quantity_row(holding, pid)).quantity == Decimal("3")

    async def test_quantity_sync_shrinks_when_marker_expired(
        self, holding: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """标记已过期（读取为 False）+ created_at 超宽限 → 正常缩量。"""

        async def _expired(ids: Any) -> dict[str, bool]:
            return {pid: False for pid in ids}

        monkeypatch.setattr(protective_quantity_sync, "_read_quantity_expanded_markers", _expired)
        aid, _bid, ca, _cb = await _seed(holding)
        old = datetime(2026, 11, 9, tzinfo=UTC)
        pid = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-marker-expired",
            quantity="3",
            created_at=old,
        )

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("1")})

        assert [item["protective_id"] for item in result["updated"]] == [pid]
        assert (await _quantity_row(holding, pid)).quantity == Decimal("1")

    async def test_quantity_sync_marker_read_failure_is_fail_closed(
        self, holding: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """标记 Redis 异常 → fail-closed 不缩，写限频风险事件。"""

        async def _broken(_ids: Any) -> None:
            return None

        monkeypatch.setattr(protective_quantity_sync, "_read_quantity_expanded_markers", _broken)
        aid, _bid, ca, _cb = await _seed(holding)
        old = datetime(2026, 11, 9, tzinfo=UTC)
        pid = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-marker-broken",
            quantity="3",
            created_at=old,
        )

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("1")})

        assert result["updated"] == []
        assert result["deferred"][0]["reason"] == service.QUANTITY_SYNC_DEFERRED_MARKER_UNAVAILABLE
        assert (await _quantity_row(holding, pid)).quantity == Decimal("3")
        async with holding.session() as session:
            rules = (
                (
                    await session.execute(
                        select(RiskEvent.rule).where(RiskEvent.rule == service.PROTECTIVE_QUANTITY_SYNC_RULE)
                    )
                )
                .scalars()
                .all()
            )
        assert rules == [service.PROTECTIVE_QUANTITY_SYNC_RULE]

    async def test_upsert_bracket_marks_only_quantity_expansion(
        self, holding: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """成交扩量写标记；新建成/缩量/同量改价不写。"""
        aid, _bid, ca, _cb = await _seed(holding)
        marked: list[str] = []

        async def _record(protective_id: str) -> None:
            marked.append(protective_id)

        monkeypatch.setattr(protective_create, "_mark_quantity_expanded", _record)
        async with holding.session() as session:
            order_id = await _seed_fill(session, ca, "rb2701", "LONG", "3100", tag="marker")

        async def _upsert(quantity: str) -> None:
            await service.upsert_bracket_from_fill(
                parent_order_id=order_id,
                account_id=ca,
                instance_id=None,
                contract="rb2701",
                symbol="rb",
                direction="LONG",
                quantity=Decimal(quantity),
                stop_loss_price=Decimal("3000"),
                take_profit_price=None,
            )

        await _upsert("2")  # 新建 ARMED，不写标记
        async with holding.session() as session:
            row = (
                await session.execute(
                    select(ProtectiveOrder).where(
                        ProtectiveOrder.parent_order_id == order_id,
                        ProtectiveOrder.kind == "STOP_LOSS",
                    )
                )
            ).scalar_one()
            pid = row.protective_id
        await _upsert("3")  # 扩量 → 写标记
        await _upsert("1")  # 缩量 → 不写
        await _upsert("1")  # 同量改价 → 不写

        assert marked == [pid]

    async def test_quantity_sync_missing_timestamp_is_fail_closed(self, holding: Database) -> None:
        """时间戳缺失时 fail-closed 跳过，不写数量/审计。"""
        aid, _bid, ca, _cb = await _seed(holding)
        row = ProtectiveOrder(
            protective_id="po-sync-no-time",
            owner_id=aid,
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            position_direction="LONG",
            kind="STOP_LOSS",
            trigger_price=Decimal("3000"),
            trigger_when="LTE",
            quantity=Decimal("3"),
            status="ARMED",
            created_by="manual",
            created_at=None,
            updated_at=None,
        )

        class _Result:
            def __init__(self, rows: list[Any]) -> None:
                self._rows = rows

            def scalars(self) -> _Result:
                return self

            def all(self) -> list[Any]:
                return self._rows

        class _FakeSession:
            def __init__(self) -> None:
                self.calls = 0
                self.added: list[Any] = []

            async def execute(self, _stmt: Any) -> _Result:
                self.calls += 1
                if self.calls == 1:
                    return _Result([row])
                return _Result([])

            def add(self, obj: Any) -> None:
                self.added.append(obj)

            async def flush(self) -> None:
                return None

        session = _FakeSession()
        now = datetime.now(UTC)
        result = await service.sync_armed_protective_quantities(
            session,  # type: ignore[arg-type]  # 测试 fake session 与真实 Session 类型不符
            account_id=ca,
            scope_totals={("rb2701", "LONG"): Decimal("1")},
            source=service.AUTO_CANCEL_SOURCE_FILL_SNAPSHOT,
            now=now,
            snapshot_at=now,
        )

        assert result["updated"] == []
        assert result["skipped"][0]["reason"] == service.QUANTITY_SYNC_SKIP_NEW_ORDER_GRACE
        assert session.added == []

    async def test_quantity_sync_oco_legs_share_min(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        stop = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-oco-stop",
            quantity="3",
            kind="STOP_LOSS",
            oco_group="oco-sync",
            trigger_price="3000",
        )
        take = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-oco-take",
            quantity="3",
            kind="TAKE_PROFIT",
            oco_group="oco-sync",
            trigger_price="3200",
        )

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("2")})

        assert {item["protective_id"] for item in result["updated"]} == {stop, take}
        assert (await _quantity_row(holding, stop)).quantity == Decimal("2")
        assert (await _quantity_row(holding, take)).quantity == Decimal("2")
        assert len(await _quantity_audits(holding)) == 2

    async def test_quantity_sync_skips_oco_group_with_non_armed_leg(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        armed = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-oco-armed",
            quantity="2",
            oco_group="oco-half",
        )
        await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-oco-filled",
            quantity="2",
            oco_group="oco-half",
            status="FILLED",
        )

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("1")})

        assert result["updated"] == []
        assert (await _quantity_row(holding, armed)).quantity == Decimal("2")
        assert result["skipped"][0]["reason"] == service.QUANTITY_SYNC_SKIP_OCO_NOT_ARMED
        assert await _quantity_audits(holding) == []

    async def test_quantity_sync_skips_roll_in_progress(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        async with holding.session() as session:
            session.add(
                RollPlan(
                    plan_id="rp-sync-active",
                    owner_id=aid,
                    account_id=ca,
                    symbol="rb",
                    old_contract="rb2701",
                    new_contract="rb2705",
                    direction="LONG",
                    trigger_source="manual",
                    status="WAITING_EXEC_BAR",
                    ownership_kind="MANUAL",
                    planned_qty=Decimal("0"),
                )
            )
        pid = await _seed_quantity_protective(holding, aid, ca, protective_id="po-sync-roll", quantity="2")

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("1")})

        assert result["updated"] == []
        assert result["skipped"][0]["reason"] == service.AUTO_CANCEL_SKIP_ROLL_IN_PROGRESS
        assert (await _quantity_row(holding, pid)).quantity == Decimal("2")
        assert await _quantity_audits(holding) == []

    async def test_quantity_sync_skips_all_roll_rows_when_requested(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        pid = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-roll-row",
            quantity="2",
            roll_plan_id="rp-terminal-row",
        )

        result = await _sync_quantities(
            holding,
            ca,
            {("rb2701", "LONG"): Decimal("1")},
            skip_all_roll_rows=True,
        )

        assert result["updated"] == []
        assert result["skipped"][0]["reason"] == service.AUTO_CANCEL_SKIP_ROLL_ROW
        assert (await _quantity_row(holding, pid)).quantity == Decimal("2")

    async def test_quantity_sync_is_idempotent(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        await _seed_quantity_protective(holding, aid, ca, protective_id="po-sync-idem", quantity="3")
        scope = {("rb2701", "LONG"): Decimal("2")}

        first = await _sync_quantities(holding, ca, scope)
        second = await _sync_quantities(holding, ca, scope)

        assert [item["after_quantity"] for item in first["updated"]] == ["2"]
        assert second["updated"] == []
        assert len(await _quantity_audits(holding)) == 1

    async def test_quantity_sync_zero_scope_does_not_write_zero(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        pid = await _seed_quantity_protective(holding, aid, ca, protective_id="po-sync-flat", quantity="2")

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("0")})

        assert result["updated"] == []
        assert result["skipped"][0]["reason"] == service.QUANTITY_SYNC_SKIP_FLAT
        assert (await _quantity_row(holding, pid)).quantity == Decimal("2")
        assert await _quantity_audits(holding) == []

    async def test_quantity_sync_audit_has_required_fields(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        await _seed_quantity_protective(holding, aid, ca, protective_id="po-sync-audit", quantity="2")

        await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("1")})

        audits = await _quantity_audits(holding)
        assert len(audits) == 1
        detail = audits[0]
        assert detail["account_id"] == ca
        assert detail["contract"] == "rb2701"
        assert detail["position_direction"] == "LONG"
        assert detail["kind"] == "STOP_LOSS"
        assert detail["protective_id"] == "po-sync-audit"
        assert detail["oco_group"] is None
        assert detail["before_quantity"] == "2"
        assert detail["after_quantity"] == "1"
        assert detail["scope_quantity"] == "1"
        assert detail["source"] == service.AUTO_CANCEL_SOURCE_FILL_SNAPSHOT
        assert detail["snapshot_at"]
        assert detail["deferred_reason"] is None

    async def test_quantity_sync_missing_scope_is_fail_closed(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        pid = await _seed_quantity_protective(holding, aid, ca, protective_id="po-sync-missing", quantity="2")

        result = await _sync_quantities(holding, ca, {})

        assert result["updated"] == []
        assert result["deferred"][0]["reason"] == (service.QUANTITY_SYNC_DEFERRED_SCOPE_UNAVAILABLE)
        assert (await _quantity_row(holding, pid)).quantity == Decimal("2")
        async with holding.session() as session:
            rules = (
                (
                    await session.execute(
                        select(RiskEvent.rule).where(RiskEvent.rule == service.PROTECTIVE_QUANTITY_SYNC_RULE)
                    )
                )
                .scalars()
                .all()
            )
        assert rules == [service.PROTECTIVE_QUANTITY_SYNC_RULE]

    async def test_quantity_sync_uses_instance_total_for_strategy_rows(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        pid = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-instance",
            quantity="2",
            instance_id="inst-sync",
        )

        result = await _sync_quantities(
            holding,
            ca,
            {("rb2701", "LONG"): Decimal("5")},
            instance_totals={("inst-sync", "rb2701", "LONG"): Decimal("1")},
        )

        assert [item["protective_id"] for item in result["updated"]] == [pid]
        assert (await _quantity_row(holding, pid)).quantity == Decimal("1")

    async def test_quantity_sync_instance_zero_does_not_write_zero(self, holding: Database) -> None:
        """策略实例持仓为 0：缩量 helper 不写 0，交由 flat sweep 撤销。"""
        aid, _bid, ca, _cb = await _seed(holding)
        pid = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-instance-flat",
            quantity="2",
            instance_id="inst-flat",
        )

        result = await _sync_quantities(
            holding,
            ca,
            {("rb2701", "LONG"): Decimal("5")},
            instance_totals={("inst-flat", "rb2701", "LONG"): Decimal("0")},
        )

        assert result["updated"] == []
        assert result["skipped"][0]["reason"] == service.QUANTITY_SYNC_SKIP_FLAT
        assert (await _quantity_row(holding, pid)).quantity == Decimal("2")
        assert await _quantity_audits(holding) == []

    async def test_quantity_sync_instance_resolver_failure_is_fail_closed(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        pid = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-instance-error",
            quantity="2",
            instance_id="inst-error",
        )

        async def _explode(_instance_id: str, _contract: str, _direction: str) -> Decimal | None:
            raise RuntimeError("trades projection unavailable")

        result = await _sync_quantities(
            holding,
            ca,
            {("rb2701", "LONG"): Decimal("5")},
            resolve_instance_total=_explode,
        )

        assert result["updated"] == []
        assert result["deferred"][0]["reason"] == (service.QUANTITY_SYNC_DEFERRED_INSTANCE_UNAVAILABLE)
        assert (await _quantity_row(holding, pid)).quantity == Decimal("2")
        async with holding.session() as session:
            rules = (
                (
                    await session.execute(
                        select(RiskEvent.rule).where(RiskEvent.rule == service.PROTECTIVE_QUANTITY_SYNC_RULE)
                    )
                )
                .scalars()
                .all()
            )
        assert rules == [service.PROTECTIVE_QUANTITY_SYNC_RULE]

    async def test_quantity_sync_locks_target_rows(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        await _seed_quantity_protective(holding, aid, ca, protective_id="po-sync-lock", quantity="2")
        statements: list[str] = []

        class _RecordingSession:
            def __init__(self, real: Any) -> None:
                self._real = real

            async def execute(self, stmt: Any) -> Any:
                statements.append(str(stmt))
                return await self._real.execute(stmt)

            def add(self, obj: Any) -> None:
                self._real.add(obj)

            async def flush(self) -> None:
                await self._real.flush()

        now = datetime.now(UTC)
        async with holding.session() as session:
            await service.sync_armed_protective_quantities(
                _RecordingSession(session),  # type: ignore[arg-type]  # 测试会话包装器与真实 Session 类型不符
                account_id=ca,
                scope_totals={("rb2701", "LONG"): Decimal("1")},
                source=service.AUTO_CANCEL_SOURCE_FILL_SNAPSHOT,
                now=now,
                snapshot_at=now,
            )

        assert any("FOR UPDATE" in stmt for stmt in statements)
