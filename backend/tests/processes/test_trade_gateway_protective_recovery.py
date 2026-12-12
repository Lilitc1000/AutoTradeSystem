"""trade_gateway 保护单重启恢复与无持仓触发用例。

由 ``test_trade_gateway.py`` 按场景拆出；仅移动定义与 import，
测试函数体/断言/parametrize/fixture 语义不变。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from futures_trading.common.market_data_dto import Tick
from futures_trading.common.risk_severity import RiskSeverity
from futures_trading.common.types import Price, Quantity
from futures_trading.processes.trade_gateway import GatewaySession, TradeGateway
from futures_trading.processes.trade_gateway_support import _ScopedBus
from futures_trading.trading.application.execution import fill_writer as fill_writer_module
from futures_trading.trading.application.execution.fill_writer import FillWriter
from futures_trading.trading.application.risk_protection import order_service as po_service
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from tests.support.protective import patch_protective_database

from ._outbox_gateway_support import patch_gateway_db
from ._trade_gateway_core_support import FakeBus, FakeExecutor, _offline_gateway, _seed_manual_account
from ._trade_gateway_protective_support import (
    _fetch_protective_row,
    _fetch_risk_events,
    _protective_session,
    _ProtectiveGateway,
    _recover_protective_orders,
    _seed_parent_fill,
    _seed_protective,
    _seed_protective_close,
    _seed_stuck_protective,
)
from ._trade_gateway_resync_support import _BEIJING

# ---- 新 P0：保护单参数重启恢复 ----


async def test_restart_restores_protective_params_and_fill_creates_brackets(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0：挂单时保护参数落库；网关重启后从 PG 恢复并随成交重建 OCO。"""
    from futures_trading.trading.application.execution import order_projection as order_projection_module

    patch_gateway_db(monkeypatch, db)
    monkeypatch.setattr(order_projection_module, "database", db)
    monkeypatch.setattr(fill_writer_module, "database", db)
    patch_protective_database(monkeypatch, db)
    account_id, _user = await _seed_manual_account(db)
    await order_projection_module.persist_order_record(
        {
            "order_id": "o-p0-2",
            "idempotency_key": "fill:o-p0-2",
            "account_id": account_id,
            "instance_id": "manual",
            "contract": "rb2701",
            "symbol": "rb",
            "direction": "LONG",
            "offset": "OPEN",
            "quantity": "2",
            "price_type": "LIMIT",
            "limit_price": "3067",
            "status": "SUBMITTED",
            "filled_quantity": "0",
            "order_ref": "777",
            "front_id": 11,
            "session_id": 22,
            "stop_loss_price": "2950",
            "take_profit_price": "3150",
            "trailing_mode": "TICKS",
            "trail_distance": "5",
        }
    )

    # “重启”：新建适配器，从 PG 恢复活动订单及其保护参数
    fill_bus = FakeBus()
    gateway = _offline_gateway(_ScopedBus(fill_bus, account_id), monkeypatch)
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=gateway,
        executor=None,
        epoch=0,
    )
    holder = TradeGateway([], dry_run=True)
    try:
        await holder._refresh_session_orders(session)
        assert gateway._protective["o-p0-2"]["stop_loss_price"] == Decimal("2950")
        assert gateway._protective["o-p0-2"]["take_profit_price"] == Decimal("3150")
        assert gateway._protective["o-p0-2"]["trailing_mode"] == "TICKS"
        assert gateway._protective["o-p0-2"]["trail_distance"] == Decimal("5")

        await gateway._on_trade(
            {
                "OrderRef": "777",
                "InstrumentID": "rb2701",
                "Volume": "2",
                "Price": "3067",
                "TradeID": "P0-2-T1",
                "TradeDate": datetime.now(_BEIJING).strftime("%Y%m%d"),
                "TradeTime": "10:00:00",
                "Direction": "0",
                "OffsetFlag": "0",
            }
        )
    finally:
        holder._quote_redis.close()

    fills = [payload for channel, payload in fill_bus.published if channel == "trade.fill"]
    assert len(fills) == 1
    assert Decimal(fills[0]["stop_loss_price"]) == Decimal("2950")
    assert Decimal(fills[0]["take_profit_price"]) == Decimal("3150")
    assert fills[0]["trailing_mode"] == "TICKS"
    assert Decimal(fills[0]["trail_distance"]) == Decimal("5")
    assert await FillWriter().persist(fills[0]) is True
    async with db.session() as db_session:
        rows = (
            (
                await db_session.execute(
                    select(models.ProtectiveOrder).where(models.ProtectiveOrder.account_id == account_id)
                )
            )
            .scalars()
            .all()
        )
    assert {row.kind for row in rows} == {"STOP_LOSS", "TAKE_PROFIT"}
    assert {row.quantity for row in rows} == {Decimal("2")}
    assert {row.status for row in rows} == {"ARMED"}


async def test_restart_recovers_executing_protective_to_armed_by_position(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """崩溃后停在 EXECUTING 的保护单按本单剩余量恢复为 ARMED。"""
    patch_protective_database(monkeypatch, db)
    patch_gateway_db(monkeypatch, db)
    owner_id, account_id = await _seed_stuck_protective(
        db, status="EXECUTING", quantity="2", parent_order_id="parent-recover"
    )
    await _seed_parent_fill(
        db,
        account_id=account_id,
        order_id="parent-recover",
        quantity="2",
        filled="2",
    )
    session = _protective_session(
        account_id, owner_id, FakeExecutor(), gateway=_ProtectiveGateway(total="1", today="1")
    )
    await _recover_protective_orders(session)
    row = await _fetch_protective_row(db)
    assert row.status == "ARMED"
    assert row.quantity == Decimal("1")
    assert "重启恢复" in str(row.error)


async def test_restart_recovery_uses_parent_remaining_not_total_position(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """多组订单同合约同方向，恢复数量必须=父单累计成交-本单已平量。"""
    patch_protective_database(monkeypatch, db)
    patch_gateway_db(monkeypatch, db)
    owner_id, account_id = await _seed_stuck_protective(
        db, status="EXECUTING", quantity="6", parent_order_id="parent-a"
    )
    # 父单 6 手；本保护单已平 2 手；另有同合约同方向其它订单 4 手。
    await _seed_parent_fill(db, account_id=account_id, order_id="parent-a", quantity="6", filled="6")
    await _seed_parent_fill(db, account_id=account_id, order_id="other-batch", quantity="4", filled="4")
    await _seed_protective_close(db, account_id=account_id, protective_id="po-w1-09", quantity="2")
    # 总持仓 8（本单剩余 4 + 其它订单 4）；旧逻辑会按 min(8, 6)=6 rearm。
    session = _protective_session(
        account_id, owner_id, FakeExecutor(), gateway=_ProtectiveGateway(total="8", today="8")
    )
    await _recover_protective_orders(session)
    row = await _fetch_protective_row(db)
    assert row.status == "ARMED"
    assert row.quantity == Decimal("4")  # 6 - 2，不得回到原量 6
    assert "父单剩余 4" in str(row.error)


async def test_restart_recovery_without_parent_keeps_executing_and_writes_p0(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """无父单无法确认本单剩余量时保持 EXECUTING + P0，不自动 rearm。"""
    patch_protective_database(monkeypatch, db)
    patch_gateway_db(monkeypatch, db)
    owner_id, account_id = await _seed_stuck_protective(db, status="EXECUTING", quantity="2")
    session = _protective_session(
        account_id, owner_id, FakeExecutor(), gateway=_ProtectiveGateway(total="2", today="2")
    )
    await _recover_protective_orders(session)
    row = await _fetch_protective_row(db)
    events = await _fetch_risk_events(db, "PROTECTIVE_RECOVERY_UNVERIFIED")
    assert row.status == "EXECUTING"
    assert row.quantity == Decimal("2")
    assert len(events) == 1
    assert events[0].severity == RiskSeverity.CRITICAL


async def test_restart_recovery_with_incomplete_trade_projection_keeps_executing(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """父单成交投影不完整时保持 EXECUTING + P0，不按总持仓 rearm。"""
    patch_protective_database(monkeypatch, db)
    patch_gateway_db(monkeypatch, db)
    owner_id, account_id = await _seed_stuck_protective(
        db, status="EXECUTING", quantity="6", parent_order_id="parent-incomplete"
    )
    # 订单表 filled=6，但成交投影只有 3 手（补拉缺失）。
    await _seed_parent_fill(
        db,
        account_id=account_id,
        order_id="parent-incomplete",
        quantity="6",
        filled="3",
    )
    async with db.session() as session:
        parent = (
            (await session.execute(select(models.Order).where(models.Order.order_id == "parent-incomplete")))
            .scalars()
            .one()
        )
        parent.filled_quantity = Decimal("6")
        parent.status = "PARTIAL"
    session = _protective_session(
        account_id, owner_id, FakeExecutor(), gateway=_ProtectiveGateway(total="6", today="6")
    )
    await _recover_protective_orders(session)
    row = await _fetch_protective_row(db)
    events = await _fetch_risk_events(db, "PROTECTIVE_RECOVERY_UNVERIFIED")
    assert row.status == "EXECUTING"
    assert row.quantity == Decimal("6")
    assert len(events) == 1
    assert events[0].severity == RiskSeverity.CRITICAL


async def test_restart_marks_triggered_protective_without_position_filled(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """崩溃后停在 TRIGGERED 且已无持仓的保护单明确置 FILLED。"""
    patch_protective_database(monkeypatch, db)
    owner_id, account_id = await _seed_stuck_protective(db, status="TRIGGERED", quantity="2")
    session = _protective_session(
        account_id, owner_id, FakeExecutor(), gateway=_ProtectiveGateway(total="0", today="0")
    )
    await _recover_protective_orders(session)
    row = await _fetch_protective_row(db)
    assert row.status == "FILLED"
    assert "重启恢复" in str(row.error)


# ---- 触发前确认无持仓 → ARMED 直接 CANCELLED（非 REJECTED） ----


async def _trigger_without_position_gateway(
    monkeypatch: pytest.MonkeyPatch,
    *,
    account_id: int,
    owner_id: int,
    gateway: Any,
    executor: Any,
) -> TradeGateway:
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=gateway,
        executor=executor,
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    gateway_obj = TradeGateway([], dry_run=True)
    gateway_obj._account_environments[account_id] = "SIM"
    monkeypatch.setattr(
        gateway_obj,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=datetime.now(UTC),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        await gateway_obj._check_protectives({account_id: session})
        await gateway_obj._check_protectives({account_id: session})
    finally:
        gateway_obj._quote_redis.close()
    return gateway_obj


async def _protective_result_audits(db: Database) -> list[dict[str, Any]]:
    async with db.session() as session:
        rows = (
            await session.execute(
                select(models.AuditLog)
                .where(models.AuditLog.action == "protective.result")
                .order_by(models.AuditLog.id)
            )
        ).scalars()
        return [dict(row.detail) for row in rows]


async def test_protective_trigger_without_position_cancels_instead_of_rejected(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """手动保护单触价但柜台已 flat：ARMED→CANCELLED，不执行、不写 error。"""
    patch_protective_database(monkeypatch, db)
    patch_gateway_db(monkeypatch, db)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    executor = FakeExecutor(db=db)
    gateway_session = _ProtectiveGateway(total="0", today="0")

    await _trigger_without_position_gateway(
        monkeypatch,
        account_id=account_id,
        owner_id=owner_id,
        gateway=gateway_session,
        executor=executor,
    )

    assert executor.calls == []
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
    assert row.status == "CANCELLED"
    assert row.error is None
    audits = await _protective_result_audits(db)
    assert audits == [
        {
            "protective_id": "po-w1-09",
            "account_id": account_id,
            "contract": "rb2701",
            "position_direction": "LONG",
            "instance_id": None,
            "symbol": "rb",
            "oco_group": None,
            "kind": "STOP_LOSS",
            "quantity": "2",
            "roll_plan_id": None,
            "before_status": "ARMED",
            "after_status": "CANCELLED",
            "reason": po_service.PROTECTIVE_CANCEL_NO_POSITION_REASON,
        }
    ]


async def test_protective_trigger_without_position_only_cancels_current_row(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """策略 instance 持仓为 0：只取消当前行，同账号其它 ARMED 行保持不动。"""
    patch_protective_database(monkeypatch, db)
    patch_gateway_db(monkeypatch, db)
    owner_id, account_id = await _seed_protective(db, instance_id="inst-flat", protective_id="po-flat")
    async with db.session() as session:
        session.add(
            models.ProtectiveOrder(
                protective_id="po-keep",
                owner_id=owner_id,
                account_id=account_id,
                contract="rb2705",
                symbol="rb",
                position_direction="LONG",
                kind="STOP_LOSS",
                trigger_price=Decimal("2000"),
                trigger_when="LTE",
                quantity=Decimal("2"),
                status="ARMED",
                created_by="manual",
            )
        )
    executor = FakeExecutor(db=db)

    await _trigger_without_position_gateway(
        monkeypatch,
        account_id=account_id,
        owner_id=owner_id,
        gateway=_ProtectiveGateway(total="0", today="0"),
        executor=executor,
    )

    assert executor.calls == []
    async with db.session() as db_session:
        rows = {row.protective_id: row for row in (await db_session.execute(select(models.ProtectiveOrder))).scalars()}
    assert rows["po-flat"].status == "CANCELLED"
    assert rows["po-flat"].error is None
    assert rows["po-keep"].status == "ARMED"
    audits = await _protective_result_audits(db)
    assert [item["protective_id"] for item in audits] == ["po-flat"]
    assert audits[0]["instance_id"] == "inst-flat"
    assert audits[0]["after_status"] == "CANCELLED"
