"""保护单测试共享 DB fixture、持仓快照替身与建单种子助手。"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from futures_trading.common.security import hash_password
from futures_trading.trading.application.risk_protection import order_service as service
from futures_trading.trading.application.risk_protection import (
    query as protective_query,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    Order,
    ProtectiveOrder,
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
