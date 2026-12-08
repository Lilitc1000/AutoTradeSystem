"""F-10 A：人工平仓任务服务层（创建/幂等/重复保护/查询/取消）。

真实 PG（``db`` fixture，测试库名必须含 ``_test``）+ 假柜台快照；
不触碰 Redis/CTP，不产生任何报单。执行器（attempt/重试/租约）在 F10-B。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select

from futures_trading.common.security import hash_password
from futures_trading.trading.application.execution import manual_close_service as service
from futures_trading.trading.application.execution.broker_position_snapshot import (
    SNAPSHOT_MISSING,
    SNAPSHOT_OK,
    BrokerPositionSnapshot,
)
from futures_trading.trading.application.execution.projections import DerivedPosition
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    ManualCloseLeg,
    ManualCloseTask,
    Order,
    TradeAccount,
    WebUser,
)

pytestmark = pytest.mark.db


def _position(
    *, contract: str = "rb2701", today: str = "1", yesterday: str = "2"
) -> DerivedPosition:
    return DerivedPosition(
        instance_id="broker",
        contract=contract,
        symbol="".join(ch for ch in contract if not ch.isdigit()),
        direction="LONG",
        quantity=Decimal(today) + Decimal(yesterday),
        today_quantity=Decimal(today),
        yesterday_quantity=Decimal(yesterday),
        avg_price=None,
    )


def _snapshot(
    *positions: DerivedPosition,
    state: str = SNAPSHOT_OK,
    detail: str = "",
) -> BrokerPositionSnapshot:
    return BrokerPositionSnapshot(
        positions=list(positions),
        state=state,
        checked_at=datetime.now(UTC) if state == SNAPSHOT_OK else None,
        detail=detail,
    )


def _request(**overrides: Any) -> service.CreateCloseTaskRequest:
    values: dict[str, Any] = {
        "contract": "rb2701",
        "direction": "SHORT",
        "offset": "CLOSE",
        "quantity": 3,
        "price_type": "MARKET",
        "limit_price": None,
        "client_request_id": None,
    }
    values.update(overrides)
    return service.CreateCloseTaskRequest(**values)


async def _seed_users(
    db: Database, *, with_active_a: bool = True, with_active_b: bool = True
) -> tuple[WebUser, WebUser, int | None, int | None]:
    async with db.session() as session:
        a = WebUser(username="mc-svc-a", password_hash=hash_password("password8"), role="user")
        b = WebUser(username="mc-svc-b", password_hash=hash_password("password8"), role="user")
        session.add_all([a, b])
        await session.flush()
        account_a = TradeAccount(
            owner_id=a.id,
            name="mc-a",
            broker_id="9999",
            user_id="mc-svc-a",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://a",
            trade_front="tcp://a",
            is_active=with_active_a,
        )
        account_b = TradeAccount(
            owner_id=b.id,
            name="mc-b",
            broker_id="9999",
            user_id="mc-svc-b",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://b",
            trade_front="tcp://b",
            is_active=with_active_b,
        )
        session.add_all([account_a, account_b])
        await session.flush()
        return a, b, int(account_a.id), int(account_b.id)


@pytest.fixture
async def close_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(service, "database", db)

    async def _active_id(_self: Any, *, owner_id: int | None = None) -> int | None:
        stmt = select(TradeAccount.id).where(TradeAccount.is_active.is_(True))
        if owner_id is not None:
            stmt = stmt.where(TradeAccount.owner_id == owner_id)
        async with db.session() as session:
            row = (await session.execute(stmt.limit(1))).scalars().first()
        return int(row) if row is not None else None

    monkeypatch.setattr(service.AccountService, "get_active_id", _active_id)
    return db


def _use_snapshot(monkeypatch: pytest.MonkeyPatch, snapshot: BrokerPositionSnapshot) -> None:
    async def _read(_account_id: int | None) -> BrokerPositionSnapshot:
        return snapshot

    monkeypatch.setattr(service, "read_broker_positions", _read)


async def _count(db: Database, model: Any) -> int:
    async with db.session() as session:
        return int((await session.execute(select(func.count()).select_from(model))).scalar_one())


async def _task_rows(db: Database) -> list[ManualCloseTask]:
    async with db.session() as session:
        return list(
            (
                await session.execute(select(ManualCloseTask).order_by(ManualCloseTask.id))
            ).scalars()
        )


async def test_create_planned_task_persists_legs_audit_and_no_order(
    close_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = close_db
    owner, _other, _account_a, _account_b = await _seed_users(db)
    _use_snapshot(monkeypatch, _snapshot(_position(today="1", yesterday="2")))

    result = await service.create_close_task(
        owner_id=owner.id, actor=owner.username, request=_request(quantity=3)
    )

    assert result["accepted"] is True
    assert result["status"] == "PENDING"
    assert result["plan_state"] == "PLANNED"
    assert result["contract"] == "rb2701"
    assert result["legs"] == [
        {"offset": "CLOSE_YESTERDAY", "planned_quantity": "2"},
        {"offset": "CLOSE_TODAY", "planned_quantity": "1"},
    ]

    tasks = await _task_rows(db)
    assert len(tasks) == 1
    task = tasks[0]
    assert task.task_id == result["task_id"]
    assert task.total_planned == Decimal("3")
    assert task.deadline_at is not None
    assert task.created_at is not None
    assert task.deadline_at - task.created_at == timedelta(minutes=30)
    assert await _count(db, ManualCloseLeg) == 2
    assert await _count(db, Order) == 0  # F10-A 不产生报单

    async with db.session() as session:
        audit = (
            await session.execute(
                select(AuditLog).where(AuditLog.action == "manual_close.task.create")
            )
        ).scalar_one()
    assert audit.actor == owner.username
    assert audit.detail["task_id"] == task.task_id
    assert audit.detail["position_source"] == "broker"
    assert audit.detail["legs"] == [
        {"leg_no": 1, "offset": "CLOSE_YESTERDAY", "planned_quantity": "2"},
        {"leg_no": 2, "offset": "CLOSE_TODAY", "planned_quantity": "1"},
    ]


async def test_client_request_id_is_idempotent(
    close_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = close_db
    owner, _other, _account_a, _account_b = await _seed_users(db)
    _use_snapshot(monkeypatch, _snapshot(_position()))

    first = await service.create_close_task(
        owner_id=owner.id,
        actor=owner.username,
        request=_request(client_request_id="req-001"),
    )
    second = await service.create_close_task(
        owner_id=owner.id,
        actor=owner.username,
        request=_request(client_request_id="req-001"),
    )

    assert first["task_id"] == second["task_id"]
    assert await _count(db, ManualCloseTask) == 1
    assert await _count(db, ManualCloseLeg) == 2


async def test_second_request_with_active_task_is_rejected(
    close_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = close_db
    owner, _other, _account_a, _account_b = await _seed_users(db)
    _use_snapshot(monkeypatch, _snapshot(_position()))

    await service.create_close_task(
        owner_id=owner.id, actor=owner.username, request=_request(quantity=1)
    )
    with pytest.raises(service.ManualCloseError) as excinfo:
        await service.create_close_task(
            owner_id=owner.id,
            actor=owner.username,
            request=_request(quantity=1, client_request_id="req-002"),
        )
    assert excinfo.value.status_code == 409
    assert excinfo.value.code == service.ERR_TASK_ACTIVE
    assert await _count(db, ManualCloseTask) == 1


async def test_inflight_close_order_blocks_but_open_order_does_not(
    close_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = close_db
    owner, _other, account_a, _account_b = await _seed_users(db)
    assert account_a is not None
    _use_snapshot(monkeypatch, _snapshot(_position()))

    async with db.session() as session:
        session.add(
            Order(
                order_id="mc-open",
                idempotency_key="mc-open",
                account_id=account_a,
                instance_id="manual",
                contract="rb2701",
                symbol="rb",
                direction="SHORT",
                offset="OPEN",
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal("3000"),
                status="SUBMITTED",
                filled_quantity=Decimal("0"),
            )
        )

    # 开仓在途委托不阻断平仓。
    created = await service.create_close_task(
        owner_id=owner.id, actor=owner.username, request=_request(quantity=1)
    )
    await service.cancel_close_task(
        created["task_id"], actor=owner.username, owner_id=owner.id
    )

    async with db.session() as session:
        session.add(
            Order(
                order_id="mc-close",
                idempotency_key="mc-close",
                account_id=account_a,
                instance_id="manual",
                contract="rb2701",
                symbol="rb",
                direction="SHORT",
                offset="CLOSE_TODAY",
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal("3000"),
                status="PARTIAL",
                filled_quantity=Decimal("0"),
            )
        )

    with pytest.raises(service.ManualCloseError) as excinfo:
        await service.create_close_task(
            owner_id=owner.id,
            actor=owner.username,
            request=_request(quantity=1, client_request_id="req-inflight"),
        )
    assert excinfo.value.status_code == 409
    assert excinfo.value.code == service.ERR_IN_FLIGHT
    assert excinfo.value.context["inflight_order_ids"] == ["mc-close"]


async def test_snapshot_unavailable_still_creates_pending_unplanned(
    close_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = close_db
    owner, _other, _account_a, _account_b = await _seed_users(db)
    _use_snapshot(
        monkeypatch,
        _snapshot(state=SNAPSHOT_MISSING, detail="没有柜台持仓快照"),
    )

    result = await service.create_close_task(
        owner_id=owner.id, actor=owner.username, request=_request()
    )

    assert result["status"] == "PENDING"
    assert result["plan_state"] == "UNPLANNED"
    assert result["legs"] == []
    tasks = await _task_rows(db)
    assert len(tasks) == 1
    assert tasks[0].last_error_code == service.ERR_SNAPSHOT_UNAVAILABLE
    assert tasks[0].last_error == "没有柜台持仓快照"
    async with db.session() as session:
        audit = (
            await session.execute(
                select(AuditLog).where(AuditLog.action == "manual_close.task.create")
            )
        ).scalar_one()
    assert audit.detail["wait_reason"] == "没有柜台持仓快照"
    assert audit.detail["position_source"] == "unavailable"


async def test_insufficient_quantity_rejects_without_task(
    close_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = close_db
    owner, _other, _account_a, _account_b = await _seed_users(db)
    _use_snapshot(monkeypatch, _snapshot(_position(today="1", yesterday="1")))

    with pytest.raises(service.ManualCloseError) as excinfo:
        await service.create_close_task(
            owner_id=owner.id, actor=owner.username, request=_request(quantity=5)
        )
    assert excinfo.value.status_code == 400
    assert excinfo.value.code == service.ERR_INSUFFICIENT
    assert excinfo.value.context["remaining"] == "2"
    assert await _count(db, ManualCloseTask) == 0
    assert await _count(db, AuditLog) == 0


async def test_zero_closeable_quantity_returns_not_available(
    close_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = close_db
    owner, _other, _account_a, _account_b = await _seed_users(db)
    _use_snapshot(monkeypatch, _snapshot())

    with pytest.raises(service.ManualCloseError) as excinfo:
        await service.create_close_task(
            owner_id=owner.id, actor=owner.username, request=_request()
        )
    assert excinfo.value.status_code == 409
    assert excinfo.value.code == service.ERR_NOT_AVAILABLE
    assert await _count(db, ManualCloseTask) == 0


async def test_explicit_bucket_only_creates_matching_single_leg(
    close_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = close_db
    owner, _other, _account_a, _account_b = await _seed_users(db)
    _use_snapshot(monkeypatch, _snapshot(_position(today="1", yesterday="2")))

    result = await service.create_close_task(
        owner_id=owner.id,
        actor=owner.username,
        request=_request(offset="CLOSE_TODAY", quantity=1),
    )
    assert result["legs"] == [{"offset": "CLOSE_TODAY", "planned_quantity": "1"}]
    await service.cancel_close_task(
        result["task_id"], actor=owner.username, owner_id=owner.id
    )

    with pytest.raises(service.ManualCloseError) as excinfo:
        await service.create_close_task(
            owner_id=owner.id,
            actor=owner.username,
            request=_request(offset="CLOSE_TODAY", quantity=2, client_request_id="req-bucket"),
        )
    assert excinfo.value.code == service.ERR_INSUFFICIENT
    assert excinfo.value.context["remaining"] == "1"


async def test_query_hides_other_users_task(
    close_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = close_db
    owner_a, owner_b, _account_a, _account_b = await _seed_users(db)
    _use_snapshot(monkeypatch, _snapshot(_position()))

    created = await service.create_close_task(
        owner_id=owner_a.id, actor=owner_a.username, request=_request(quantity=1)
    )
    task = await service.get_close_task(created["task_id"], owner_id=owner_a.id)
    assert task["task_id"] == created["task_id"]
    assert task["result"] is None
    assert task["inflight_order_ids"] == []

    with pytest.raises(service.ManualCloseError) as excinfo:
        await service.get_close_task(created["task_id"], owner_id=owner_b.id)
    assert excinfo.value.status_code == 404
    assert excinfo.value.code == service.ERR_NOT_FOUND

    tasks = await service.list_close_tasks(owner_id=owner_b.id, status="active")
    assert tasks == {"close_tasks": []}


async def test_cancel_is_idempotent_and_audited_without_order_cancel(
    close_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = close_db
    owner, _other, _account_a, _account_b = await _seed_users(db)
    _use_snapshot(monkeypatch, _snapshot(_position()))

    created = await service.create_close_task(
        owner_id=owner.id, actor=owner.username, request=_request(quantity=1)
    )
    first = await service.cancel_close_task(
        created["task_id"], actor=owner.username, owner_id=owner.id
    )
    assert first == {
        "task_id": created["task_id"],
        "status": "CANCELLED",
        "cancelled": True,
    }
    second = await service.cancel_close_task(
        created["task_id"], actor=owner.username, owner_id=owner.id
    )
    assert second["status"] == "CANCELLED"
    assert second["cancelled"] is False

    tasks = await _task_rows(db)
    assert tasks[0].status == "CANCELLED"
    assert tasks[0].cancelled_at is not None
    async with db.session() as session:
        audits = list(
            (
                await session.execute(
                    select(AuditLog).where(AuditLog.action == "manual_close.task.cancelled")
                )
            ).scalars()
        )
        legs = list((await session.execute(select(ManualCloseLeg))).scalars())
    assert len(audits) == 1
    assert audits[0].detail["auto_cancel_orders"] is False
    assert all(leg.status == "CANCELLED" for leg in legs)
    assert await _count(db, Order) == 0


async def test_create_requires_active_account(
    close_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = close_db
    _owner_a, owner_b, _account_a, _account_b = await _seed_users(db, with_active_b=False)
    _use_snapshot(monkeypatch, _snapshot(_position()))

    with pytest.raises(service.ManualCloseError) as excinfo:
        await service.create_close_task(
            owner_id=owner_b.id, actor=owner_b.username, request=_request()
        )
    assert excinfo.value.status_code == 409
    assert excinfo.value.code == service.ERR_NO_ACTIVE_ACCOUNT
    assert await _count(db, ManualCloseTask) == 0


async def test_unknown_contract_is_rejected(
    close_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = close_db
    owner, _other, _account_a, _account_b = await _seed_users(db)
    _use_snapshot(monkeypatch, _snapshot(_position()))

    with pytest.raises(service.ManualCloseError) as excinfo:
        await service.create_close_task(
            owner_id=owner.id,
            actor=owner.username,
            request=_request(contract="zz9999"),
        )
    assert excinfo.value.status_code == 400
    assert excinfo.value.code == service.ERR_UNKNOWN_CONTRACT
    assert await _count(db, ManualCloseTask) == 0
