"""F-07：保护单自动状态变更审计（触发/OCO 撤销/结果/rearm）。

状态机变更由 trade_gateway 自动驱动；每次实际迁移必须在同一事务写
``audit_log``，否则触发、OCO 兄弟撤销和重新武装都不可追溯。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from futures_trading.common.security import hash_password
from futures_trading.trading.application import protective_order_service as service
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    ProtectiveOrder,
    TradeAccount,
    WebUser,
)

pytestmark = pytest.mark.asyncio


async def _seed(db: Database) -> tuple[int, int]:
    """两个 ARMED OCO 腿；返回 (stop_id, take_id)。"""
    async with db.session() as session:
        user = WebUser(
            username="status-audit", password_hash=hash_password("password8"), role="user"
        )
        session.add(user)
        await session.flush()
        account = TradeAccount(
            owner_id=user.id,
            name="status-audit-acct",
            broker_id="9999",
            user_id="status-audit",
            encrypted_password="x",
            md_front="tcp://md",
            trade_front="tcp://td",
        )
        session.add(account)
        await session.flush()
        stop = ProtectiveOrder(
            protective_id="audit-stop",
            owner_id=user.id,
            account_id=account.id,
            contract="rb2701",
            symbol="rb",
            position_direction="LONG",
            kind="STOP_LOSS",
            trigger_price=Decimal("3000"),
            trigger_when="LTE",
            quantity=Decimal("2"),
            trailing_mode="NONE",
            oco_group="audit-oco",
            status="ARMED",
        )
        take = ProtectiveOrder(
            protective_id="audit-take",
            owner_id=user.id,
            account_id=account.id,
            contract="rb2701",
            symbol="rb",
            position_direction="LONG",
            kind="TAKE_PROFIT",
            trigger_price=Decimal("3200"),
            trigger_when="GTE",
            quantity=Decimal("2"),
            trailing_mode="NONE",
            oco_group="audit-oco",
            status="ARMED",
        )
        session.add_all([stop, take])
        await session.flush()
        return stop.id, take.id


async def _audits(db: Database) -> list[AuditLog]:
    async with db.session() as session:
        return list(
            (await session.execute(select(AuditLog).order_by(AuditLog.id))).scalars().all()
        )


async def test_trigger_and_oco_cancel_write_audit(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "database", db)
    stop_id, take_id = await _seed(db)

    assert await service.claim_triggered(stop_id, actor="trade_gateway") is True

    async with db.session() as session:
        take = await session.get(ProtectiveOrder, take_id)
        stop = await session.get(ProtectiveOrder, stop_id)
    assert stop is not None and stop.status == "TRIGGERED"
    assert take is not None and take.status == "CANCELLED"

    rows = await _audits(db)
    actions = [row.action for row in rows]
    assert actions == ["protective.oco.cancel", "protective.trigger"]
    trigger = rows[1].detail
    assert trigger["protective_id"] == "audit-stop"
    assert trigger["before_status"] == "ARMED"
    assert trigger["after_status"] == "TRIGGERED"
    assert trigger["oco_cancelled"] == ["audit-take"]
    oco = rows[0].detail
    assert oco["protective_id"] == "audit-take"
    assert oco["before_status"] == "ARMED"
    assert oco["after_status"] == "CANCELLED"


async def test_result_and_rearm_write_audit_idempotently(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "database", db)
    stop_id, _ = await _seed(db)
    quote_ts = datetime.now(UTC)
    await service.claim_triggered(
        stop_id, quote_source="tq_fallback", quote_ts=quote_ts, reduce_only=True
    )
    await service.mark_triggered_result(stop_id, status="EXECUTING")
    # 重复写同一状态幂等：不重复审计
    await service.mark_triggered_result(stop_id, status="EXECUTING")
    await service.rearm_protective(stop_id, quantity=Decimal("1"))

    async with db.session() as session:
        stop = await session.get(ProtectiveOrder, stop_id)
    assert stop is not None
    assert stop.status == "ARMED"
    assert stop.quantity == Decimal("1")
    # 回 ARMED 必须清掉上一轮触发行情证据，避免误当成当前触发依据。
    assert stop.trigger_quote_source is None
    assert stop.trigger_quote_ts is None

    actions = [row.action for row in await _audits(db)]
    assert actions == [
        "protective.oco.cancel",
        "protective.trigger",
        "protective.result",
        "protective.rearm",
    ]
    assert actions.count("protective.result") == 1


async def test_rejected_result_is_audited(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "database", db)
    stop_id, _ = await _seed(db)
    await service.claim_triggered(stop_id)
    await service.mark_triggered_result(stop_id, status="REJECTED", error="无持仓")

    rows = await _audits(db)
    result = next(row for row in rows if row.action == "protective.result")
    assert result.detail["before_status"] == "TRIGGERED"
    assert result.detail["after_status"] == "REJECTED"
    assert result.detail["error"] == "无持仓"
