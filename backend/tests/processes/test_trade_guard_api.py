"""Trade Guard API：权限/配置/确认/控制/批量撤单/手动单预检（真实 PG）。"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from futures_trading.trading.application.execution import trade_guard_admin
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import manual_order as manual_module
from futures_trading.trading.router import trade_guard as tg_router
from tests.support.trade_guard import (
    seed_guard_account,
    seed_order_row,
    seed_user,
    set_control,
)

pytestmark = pytest.mark.asyncio


async def _fake_session_reader(_account_id: int) -> dict[str, Any]:
    return {
        "source": "reconcile_status",
        "ready": True,
        "status": "ready",
        "checked_at": None,
        "last_sync_at": None,
        "last_success_at": None,
        "error": None,
        "error_class": None,
        "retry_count": 0,
    }


@pytest.fixture
async def tg_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(tg_router, "database", db)
    monkeypatch.setattr(manual_module, "database", db)
    monkeypatch.setattr(trade_guard_admin, "read_session_readiness", _fake_session_reader)
    return db


async def _seed_tg_owner(db: Database) -> tuple[models.WebUser, models.TradeAccount]:
    owner = await seed_user(db)
    account = await seed_guard_account(db, owner_id=owner.id)
    return owner, account


async def _seed_guard_risk_event(
    db: Database,
    *,
    account_id: int,
    rule: str = "TRADE_GUARD_BLOCK",
    code: str = "TRADE_GUARD_SUSPEND_OPEN",
    message: str = "交易保护：测试风险事件",
) -> int:
    async with db.session() as session:
        event = models.RiskEvent(
            rule=rule,
            severity="HIGH",
            instance_id="i1",
            detail={
                "account_id": account_id,
                "event_type": "ORDER_BLOCKED" if rule == "TRADE_GUARD_BLOCK" else "THRESHOLD_WARNING",
                "code": code,
                "message": message,
            },
        )
        session.add(event)
        await session.flush()
        event_id = int(event.id)
        session.expunge(event)
    return event_id


async def _tg_audits(db: Database, action: str) -> list[models.AuditLog]:
    async with db.session() as session:
        return list(
            (await session.execute(select(models.AuditLog).where(models.AuditLog.action == action))).scalars().all()
        )


async def test_status_permissions_defaults_and_duplicate_window(tg_db: Database) -> None:
    owner, account = await _seed_tg_owner(tg_db)
    other = await seed_user(tg_db)
    admin = await seed_user(tg_db, role="admin")

    result = await tg_router.get_trade_guard_status(owner, account_id=account.id)
    assert result["account_id"] == account.id
    assert result["modes"] == {"effective": "ACTIVE", "global": "ACTIVE", "account": "ACTIVE"}
    assert result["approval"]["required"] is False
    assert result["approval"]["programmatic_approved"] is False
    assert result["config"]["max_order_lots"] == 1000
    assert result["config"]["duplicate_window_seconds"] == 10
    assert result["counts"]["today"] == {"orders": 0, "cancels": 0}
    assert result["counts"]["duplicate_window"] == {
        "window_seconds": 10,
        "orders": 0,
        "max_signature_count": 0,
        "warn": 3,
        "block": 20,
    }
    assert result["session"]["ready"] is True

    with pytest.raises(HTTPException) as exc_info:
        await tg_router.get_trade_guard_status(other, account_id=account.id)
    assert exc_info.value.status_code == 404

    admin_result = await tg_router.get_trade_guard_status(admin, account_id=account.id)
    assert admin_result["account_id"] == account.id


async def test_config_update_validation_and_audit(tg_db: Database) -> None:
    owner, account = await _seed_tg_owner(tg_db)
    other = await seed_user(tg_db)

    result = await tg_router.update_trade_guard_config(
        tg_router.TradeGuardConfigIn(
            account_id=account.id,
            config={"max_order_lots": 5, "orders_per_day_warn": 6, "orders_per_day_block": 7},
        ),
        owner,
    )
    assert result["config"]["max_order_lots"] == 5
    assert result["config"]["orders_per_day_warn"] == 6
    assert len(await _tg_audits(tg_db, "trade_guard.config.update")) == 1
    async with tg_db.session() as session:
        row = await session.get(models.AccountTradeGuard, account.id)
        assert row is not None and row.config["max_order_lots"] == 5
        assert row.updated_by == owner.username

    with pytest.raises(HTTPException) as exc_info:
        await tg_router.update_trade_guard_config(
            tg_router.TradeGuardConfigIn(
                account_id=account.id, config={"orders_per_sec_warn": 9, "orders_per_sec_block": 2}
            ),
            owner,
        )
    assert exc_info.value.status_code == 422
    assert exc_info.value.detail["code"] == "TRADE_GUARD_CONFIG_INVALID"

    with pytest.raises(HTTPException) as exc_info:
        await tg_router.update_trade_guard_config(
            tg_router.TradeGuardConfigIn(account_id=account.id, config={"nope": 1}), owner
        )
    assert exc_info.value.status_code == 422

    with pytest.raises(HTTPException) as exc_info:
        await tg_router.update_trade_guard_config(
            tg_router.TradeGuardConfigIn(account_id=account.id, config={"max_order_lots": 1}),
            other,
        )
    assert exc_info.value.status_code == 404


async def test_approval_admin_only_requires_reference(tg_db: Database) -> None:
    owner, _sim = await _seed_tg_owner(tg_db)
    live = await seed_guard_account(tg_db, owner_id=owner.id, environment="LIVE", is_active=False)
    admin = await seed_user(tg_db, role="admin")

    with pytest.raises(HTTPException) as exc_info:
        await tg_router.update_trade_guard_approval(
            tg_router.TradeGuardApprovalIn(account_id=live.id, approved=True, reference="ref-1"),
            owner,
        )
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail["code"] == "ADMIN_ONLY"

    with pytest.raises(HTTPException) as exc_info:
        await tg_router.update_trade_guard_approval(
            tg_router.TradeGuardApprovalIn(account_id=live.id, approved=True, reference="  "),
            admin,
        )
    assert exc_info.value.status_code == 422
    assert exc_info.value.detail["code"] == "TRADE_GUARD_REFERENCE_REQUIRED"

    result = await tg_router.update_trade_guard_approval(
        tg_router.TradeGuardApprovalIn(account_id=live.id, approved=True, reference="期货公司确认函-001"),
        admin,
    )
    approval = result["approval"]
    assert approval["required"] is True
    assert approval["programmatic_approved"] is True
    assert approval["reference"] == "期货公司确认函-001"
    assert approval["approved_by"] == admin.username
    assert approval["approved_at"] is not None
    assert len(await _tg_audits(tg_db, "trade_guard.approval.update")) == 1

    status = await tg_router.get_trade_guard_status(owner, account_id=live.id)
    assert status["approval"]["programmatic_approved"] is True

    revoked = await tg_router.update_trade_guard_approval(
        tg_router.TradeGuardApprovalIn(account_id=live.id, approved=False),
        admin,
    )
    assert revoked["approval"]["programmatic_approved"] is False
    assert revoked["approval"]["reference"] is None
    assert revoked["approval"]["approved_at"] is None


async def test_control_scope_permissions_and_effective_mode(tg_db: Database) -> None:
    owner, account = await _seed_tg_owner(tg_db)
    other = await seed_user(tg_db)
    admin = await seed_user(tg_db, role="admin")

    result = await tg_router.set_trade_guard_control(
        tg_router.TradeGuardControlIn(scope="account", account_id=account.id, mode="SUSPEND_OPEN", reason="异常行情"),
        owner,
    )
    assert result["modes"]["effective"] == "SUSPEND_OPEN"
    assert result["modes"]["account"] == "SUSPEND_OPEN"
    assert len(await _tg_audits(tg_db, "trade_guard.control.set")) == 1

    with pytest.raises(HTTPException) as exc_info:
        await tg_router.set_trade_guard_control(
            tg_router.TradeGuardControlIn(scope="account", account_id=account.id, mode="HALT_ALL", reason="x"),
            other,
        )
    assert exc_info.value.status_code == 404

    with pytest.raises(HTTPException) as exc_info:
        await tg_router.set_trade_guard_control(
            tg_router.TradeGuardControlIn(scope="global", mode="HALT_ALL", reason="x"),
            owner,
        )
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail["code"] == "ADMIN_ONLY"

    with pytest.raises(HTTPException) as exc_info:
        await tg_router.set_trade_guard_control(
            tg_router.TradeGuardControlIn(scope="account", account_id=account.id, mode="ACTIVE", reason=" "),
            owner,
        )
    assert exc_info.value.status_code == 422
    assert exc_info.value.detail["code"] == "TRADE_GUARD_REASON_REQUIRED"

    global_result = await tg_router.set_trade_guard_control(
        tg_router.TradeGuardControlIn(scope="global", mode="HALT_ALL", reason="全局演练"),
        admin,
    )
    assert global_result["modes"] == {"global": "HALT_ALL"}
    status = await tg_router.get_trade_guard_status(owner, account_id=account.id)
    assert status["modes"]["effective"] == "HALT_ALL"
    assert status["modes"]["global"] == "HALT_ALL"
    assert status["modes"]["account"] == "SUSPEND_OPEN"


async def test_batch_cancel_selection_mode_first_and_inflight(tg_db: Database) -> None:
    owner, account = await _seed_tg_owner(tg_db)
    other_account = await seed_guard_account(tg_db, owner_id=owner.id, is_active=False)
    await seed_order_row(tg_db, account_id=account.id, order_id="o-a", status="SUBMITTED")
    await seed_order_row(
        tg_db, account_id=account.id, order_id="o-b", status="PARTIAL", quantity="2", filled_quantity="1"
    )
    await seed_order_row(
        tg_db, account_id=account.id, order_id="o-term", status="FILLED", quantity="1", filled_quantity="1"
    )
    await seed_order_row(tg_db, account_id=other_account.id, order_id="o-other", status="SUBMITTED")

    with pytest.raises(HTTPException) as exc_info:
        await tg_router.batch_cancel_trade_guard(
            tg_router.TradeGuardBatchCancelIn(account_id=account.id, order_ids=[]), owner
        )
    assert exc_info.value.status_code == 422
    assert exc_info.value.detail["code"] == "TRADE_GUARD_BATCH_CANCEL_INVALID"
    async with tg_db.session() as session:
        assert (await session.execute(select(func.count(models.OrderOutbox.id)))).scalar_one() == 0
        assert await session.get(models.TradeControl, f"ACCOUNT:{account.id}") is None

    with pytest.raises(HTTPException) as exc_info:
        await tg_router.batch_cancel_trade_guard(
            tg_router.TradeGuardBatchCancelIn(account_id=account.id, order_ids=["o-a", "o-other"]), owner
        )
    assert exc_info.value.status_code == 422
    assert exc_info.value.detail["code"] == "TRADE_GUARD_BATCH_CANCEL_INVALID"
    async with tg_db.session() as session:
        assert (await session.execute(select(func.count(models.OrderOutbox.id)))).scalar_one() == 0
        assert await session.get(models.TradeControl, f"ACCOUNT:{account.id}") is None

    result = await tg_router.batch_cancel_trade_guard(
        tg_router.TradeGuardBatchCancelIn(account_id=account.id, order_ids=["o-a", "o-b", "o-term"], reason="人工撤单"),
        owner,
    )
    assert {item["order_id"] for item in result["accepted"]} == {"o-a", "o-b"}
    assert {item["order_id"] for item in result["skipped"]} == {"o-term"}
    assert result["modes"]["effective"] == "SUSPEND_OPEN"
    assert result["modes"]["account"] == "SUSPEND_OPEN"
    async with tg_db.session() as session:
        control = await session.get(models.TradeControl, f"ACCOUNT:{account.id}")
        assert control is not None and control.mode == "SUSPEND_OPEN"
        outbox_rows = (await session.execute(select(models.OrderOutbox))).scalars().all()
        assert {row.target_order_id for row in outbox_rows if row.command_type == "CANCEL"} == {"o-a", "o-b"}
    assert len(await _tg_audits(tg_db, "trade_guard.control.set")) == 1
    assert len(await _tg_audits(tg_db, "trade_guard.batch_cancel")) == 1

    again = await tg_router.batch_cancel_trade_guard(
        tg_router.TradeGuardBatchCancelIn(account_id=account.id, order_ids=["o-a"]), owner
    )
    assert again["accepted"] == []
    assert again["skipped"][0]["order_id"] == "o-a"
    assert "在途撤单" in again["skipped"][0]["reason"]


async def test_batch_cancel_contract_filter_does_not_touch_other_contract(tg_db: Database) -> None:
    owner, account = await _seed_tg_owner(tg_db)
    await seed_order_row(tg_db, account_id=account.id, order_id="o-rb", contract="rb2701", symbol="rb")
    await seed_order_row(tg_db, account_id=account.id, order_id="o-hc", contract="hc2701", symbol="hc")
    result = await tg_router.batch_cancel_trade_guard(
        tg_router.TradeGuardBatchCancelIn(account_id=account.id, contract="hc2701"), owner
    )
    assert [item["order_id"] for item in result["accepted"]] == ["o-hc"]
    async with tg_db.session() as session:
        rows = (await session.execute(select(models.OrderOutbox))).scalars().all()
        assert [row.target_order_id for row in rows if row.command_type == "CANCEL"] == ["o-hc"]


async def test_batch_cancel_all_excludes_historical_terminal_orders_from_skipped(
    tg_db: Database,
) -> None:
    owner, account = await _seed_tg_owner(tg_db)
    other_account = await seed_guard_account(tg_db, owner_id=owner.id, is_active=False)
    await seed_order_row(tg_db, account_id=account.id, order_id="o-active-submitted", status="SUBMITTED")
    await seed_order_row(
        tg_db, account_id=account.id, order_id="o-active-partial", status="PARTIAL", quantity="2", filled_quantity="1"
    )
    await seed_order_row(
        tg_db, account_id=account.id, order_id="o-hist-filled", status="FILLED", quantity="1", filled_quantity="1"
    )
    await seed_order_row(
        tg_db, account_id=account.id, order_id="o-hist-cancelled", status="CANCELLED", quantity="1", filled_quantity="0"
    )
    await seed_order_row(
        tg_db, account_id=account.id, order_id="o-hist-rejected", status="REJECTED", quantity="1", filled_quantity="0"
    )
    await seed_order_row(
        tg_db,
        account_id=account.id,
        order_id="o-partial-no-remaining",
        status="PARTIAL",
        quantity="1",
        filled_quantity="1",
    )
    await seed_order_row(tg_db, account_id=other_account.id, order_id="o-other-active", status="SUBMITTED")

    result = await tg_router.batch_cancel_trade_guard(tg_router.TradeGuardBatchCancelIn(account_id=account.id), owner)

    assert {item["order_id"] for item in result["accepted"]} == {
        "o-active-submitted",
        "o-active-partial",
    }
    assert result["skipped"] == []
    assert result["modes"]["account"] == "SUSPEND_OPEN"
    async with tg_db.session() as session:
        rows = (await session.execute(select(models.OrderOutbox))).scalars().all()
        assert {row.target_order_id for row in rows if row.command_type == "CANCEL"} == {
            "o-active-submitted",
            "o-active-partial",
        }
    audits = await _tg_audits(tg_db, "trade_guard.batch_cancel")
    assert len(audits) == 1
    assert audits[0].detail["skipped"] == []
    assert {item["order_id"] for item in audits[0].detail["accepted"]} == {
        "o-active-submitted",
        "o-active-partial",
    }


async def test_batch_cancel_contract_filter_excludes_historical_terminal_orders(
    tg_db: Database,
) -> None:
    owner, account = await _seed_tg_owner(tg_db)
    await seed_order_row(tg_db, account_id=account.id, order_id="o-hc-active", contract="hc2701", symbol="hc")
    await seed_order_row(
        tg_db,
        account_id=account.id,
        order_id="o-hc-filled",
        contract="hc2701",
        symbol="hc",
        status="FILLED",
        quantity="1",
        filled_quantity="1",
    )
    await seed_order_row(
        tg_db, account_id=account.id, order_id="o-hc-cancelled", contract="hc2701", symbol="hc", status="CANCELLED"
    )
    await seed_order_row(tg_db, account_id=account.id, order_id="o-rb-active", contract="rb2701", symbol="rb")
    await seed_order_row(
        tg_db,
        account_id=account.id,
        order_id="o-rb-filled",
        contract="rb2701",
        symbol="rb",
        status="FILLED",
        quantity="1",
        filled_quantity="1",
    )

    result = await tg_router.batch_cancel_trade_guard(
        tg_router.TradeGuardBatchCancelIn(account_id=account.id, contract="hc2701"), owner
    )

    assert [item["order_id"] for item in result["accepted"]] == ["o-hc-active"]
    assert result["skipped"] == []
    async with tg_db.session() as session:
        rows = (await session.execute(select(models.OrderOutbox))).scalars().all()
        assert [row.target_order_id for row in rows if row.command_type == "CANCEL"] == ["o-hc-active"]


async def test_manual_order_precheck_blocks_without_outbox_or_attempt(
    tg_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner, account = await _seed_tg_owner(tg_db)

    async def _no_lock(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(manual_module, "ensure_no_locked_position", _no_lock)
    await set_control(tg_db, f"ACCOUNT:{account.id}", "HALT_ALL")
    payload = manual_module.ManualOrderIn(
        account_id=account.id,
        contract="rb2701",
        direction="LONG",
        offset="OPEN",
        quantity=1,
        limit_price="3000",
    )
    with pytest.raises(HTTPException) as exc_info:
        await manual_module.place_manual_order(payload, owner)
    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["code"] == "TRADE_GUARD_HALT_ALL"
    assert "HALT_ALL" in exc_info.value.detail["message"]
    async with tg_db.session() as session:
        assert (await session.execute(select(func.count(models.OrderOutbox.id)))).scalar_one() == 0
        assert (await session.execute(select(func.count(models.TradeOrderAttempt.id)))).scalar_one() == 0
        block_events = (
            (await session.execute(select(models.RiskEvent).where(models.RiskEvent.rule == "TRADE_GUARD_BLOCK")))
            .scalars()
            .all()
        )
        assert block_events and block_events[0].detail["stage"] == "precheck"
        assert "manual_order" not in {
            row.action for row in (await session.execute(select(models.AuditLog))).scalars().all()
        }

    await set_control(tg_db, f"ACCOUNT:{account.id}", "ACTIVE")
    result = await manual_module.place_manual_order(payload, owner)
    assert result["accepted"] is True and result["queued"] is True
    async with tg_db.session() as session:
        assert (await session.execute(select(func.count(models.OrderOutbox.id)))).scalar_one() == 1


async def test_manual_order_precheck_validation_422(tg_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    owner, account = await _seed_tg_owner(tg_db)

    async def _no_lock(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(manual_module, "ensure_no_locked_position", _no_lock)
    async with tg_db.session() as session:
        row = models.AccountTradeGuard(account_id=account.id, config={"max_order_lots": 1})
        session.add(row)
    payload = manual_module.ManualOrderIn(
        account_id=account.id,
        contract="rb2701",
        direction="LONG",
        offset="OPEN",
        quantity=2,
        limit_price="3000",
    )
    with pytest.raises(HTTPException) as exc_info:
        await manual_module.place_manual_order(payload, owner)
    assert exc_info.value.status_code == 422
    assert exc_info.value.detail["code"] == "ORDER_LOTS_EXCEEDED"
    async with tg_db.session() as session:
        assert (await session.execute(select(func.count(models.OrderOutbox.id)))).scalar_one() == 0
        assert (await session.execute(select(func.count(models.TradeOrderAttempt.id)))).scalar_one() == 0


async def test_ack_persists_per_user_isolated_and_new_events_stay_unread(tg_db: Database) -> None:
    owner, account = await _seed_tg_owner(tg_db)
    admin = await seed_user(tg_db, role="admin")
    stranger = await seed_user(tg_db)
    e1 = await _seed_guard_risk_event(tg_db, account_id=account.id, code="ORDER_BLOCKED", message="第一条")
    e2 = await _seed_guard_risk_event(
        tg_db, account_id=account.id, rule="TRADE_GUARD_WARN", code="ORDER_RATE_WARN", message="第二条"
    )

    initial = await tg_router.get_trade_guard_status(owner, account_id=account.id)
    assert {event["id"]: event["acknowledged"] for event in initial["recent_risk_events"]} == {
        e1: False,
        e2: False,
    }

    # 非 owner/admin 不能 ack（不泄露账号存在性）。
    with pytest.raises(HTTPException) as exc_info:
        await tg_router.acknowledge_trade_guard_risks(
            tg_router.TradeGuardAckIn(account_id=account.id, event_ids=[e1]), stranger
        )
    assert exc_info.value.status_code == 404

    owner_ack = await tg_router.acknowledge_trade_guard_risks(
        tg_router.TradeGuardAckIn(account_id=account.id, event_ids=[e1]), owner
    )
    assert owner_ack == {"acknowledged_ids": [e1], "unread_count": 1}

    # 重新查询（新 service/session）仍为已读；另一用户仍未见已读。
    owner_status = await tg_router.get_trade_guard_status(owner, account_id=account.id)
    assert {event["id"]: event["acknowledged"] for event in owner_status["recent_risk_events"]} == {
        e1: True,
        e2: False,
    }
    admin_status = await tg_router.get_trade_guard_status(admin, account_id=account.id)
    assert {event["id"]: event["acknowledged"] for event in admin_status["recent_risk_events"]} == {
        e1: False,
        e2: False,
    }
    assert all("acknowledged" in event for event in admin_status["recent_risk_events"])

    admin_ack = await tg_router.acknowledge_trade_guard_risks(
        tg_router.TradeGuardAckIn(account_id=account.id, event_ids=[e2]), admin
    )
    assert admin_ack == {"acknowledged_ids": [e2], "unread_count": 1}
    admin_status = await tg_router.get_trade_guard_status(admin, account_id=account.id)
    assert {event["id"]: event["acknowledged"] for event in admin_status["recent_risk_events"]} == {
        e1: False,
        e2: True,
    }

    # 新事件默认未读；不影响此前已读记录。
    e3 = await _seed_guard_risk_event(tg_db, account_id=account.id, code="ORDER_RATE_BLOCK_REACHED")
    owner_status = await tg_router.get_trade_guard_status(owner, account_id=account.id)
    assert {event["id"]: event["acknowledged"] for event in owner_status["recent_risk_events"]} == {
        e1: True,
        e2: False,
        e3: False,
    }
    admin_status = await tg_router.get_trade_guard_status(admin, account_id=account.id)
    assert {event["id"]: event["acknowledged"] for event in admin_status["recent_risk_events"]} == {
        e1: False,
        e2: True,
        e3: False,
    }

    async with tg_db.session() as session:
        acks = (await session.execute(select(models.TradeGuardEventAck))).scalars().all()
        assert {(row.user_id, row.risk_event_id, row.account_id) for row in acks} == {
            (owner.id, e1, account.id),
            (admin.id, e2, account.id),
        }
        assert all(row.acknowledged_at is not None for row in acks)


async def test_ack_is_idempotent_and_writes_audit(tg_db: Database) -> None:
    owner, account = await _seed_tg_owner(tg_db)
    event_id = await _seed_guard_risk_event(tg_db, account_id=account.id)

    first = await tg_router.acknowledge_trade_guard_risks(
        tg_router.TradeGuardAckIn(account_id=account.id, event_ids=[event_id]), owner
    )
    second = await tg_router.acknowledge_trade_guard_risks(
        tg_router.TradeGuardAckIn(account_id=account.id, event_ids=[event_id, event_id]), owner
    )
    assert first == {"acknowledged_ids": [event_id], "unread_count": 0}
    assert second == {"acknowledged_ids": [event_id], "unread_count": 0}

    async with tg_db.session() as session:
        acks = (await session.execute(select(models.TradeGuardEventAck))).scalars().all()
        assert len(acks) == 1
        assert (acks[0].user_id, acks[0].risk_event_id, acks[0].account_id) == (
            owner.id,
            event_id,
            account.id,
        )
    audits = await _tg_audits(tg_db, "trade_guard.risk.ack")
    assert len(audits) == 2
    assert all(audit.actor == owner.username for audit in audits)
    assert audits[0].detail["account_id"] == account.id
    assert audits[0].detail["event_ids"] == [event_id]
    assert audits[0].detail["newly_acknowledged_ids"] == [event_id]
    assert audits[1].detail["newly_acknowledged_ids"] == []
    assert audits[1].detail["already_acknowledged_count"] == 1
    assert audits[1].detail["unread_count"] == 0


async def test_ack_rejects_cross_account_and_non_guard_events_atomically(tg_db: Database) -> None:
    owner, account = await _seed_tg_owner(tg_db)
    other_account = await seed_guard_account(tg_db, owner_id=owner.id, is_active=False)
    valid_id = await _seed_guard_risk_event(tg_db, account_id=account.id)
    other_account_event = await _seed_guard_risk_event(tg_db, account_id=other_account.id)
    non_guard_event = await _seed_guard_risk_event(tg_db, account_id=account.id, rule="OTHER_RULE", code="NOT_GUARD")

    for bad_ids in (
        [valid_id, other_account_event],
        [valid_id, non_guard_event],
        [valid_id, 99999999],
        [],
        [valid_id] * 201,
    ):
        with pytest.raises(HTTPException) as exc_info:
            await tg_router.acknowledge_trade_guard_risks(
                tg_router.TradeGuardAckIn(account_id=account.id, event_ids=bad_ids), owner
            )
        assert exc_info.value.status_code == 422
        assert exc_info.value.detail["code"] == "TRADE_GUARD_ACK_INVALID"

    with pytest.raises(HTTPException) as exc_info:
        await tg_router.acknowledge_trade_guard_risks(
            tg_router.TradeGuardAckIn(account_id=account.id, event_ids=None), owner
        )
    assert exc_info.value.status_code == 422
    assert exc_info.value.detail["code"] == "TRADE_GUARD_ACK_INVALID"

    # 整批拒绝：有效事件也不能被部分写入。
    async with tg_db.session() as session:
        assert (await session.execute(select(func.count()).select_from(models.TradeGuardEventAck))).scalar_one() == 0
    assert await _tg_audits(tg_db, "trade_guard.risk.ack") == []

    ok = await tg_router.acknowledge_trade_guard_risks(
        tg_router.TradeGuardAckIn(account_id=account.id, event_ids=[valid_id]), owner
    )
    assert ok == {"acknowledged_ids": [valid_id], "unread_count": 0}
