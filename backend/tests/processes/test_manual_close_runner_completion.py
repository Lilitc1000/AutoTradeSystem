"""人工平仓：完成收敛、ownership 释放与实时持仓确认。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import update

from futures_trading.common.types import ZERO
from futures_trading.trading.application.execution import manual_close_runner as runner_module
from futures_trading.trading.application.execution.manual_close_runner import (
    RealtimePosition,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    ManualCloseAttempt,
    ManualCloseTask,
    Order,
    StrategyPositionOwnership,
)

from ._manual_close_runner_support import (
    FakeClock,
    FakeExecutor,
    FakeGateway,
    FakeSession,
    _count,
    _load_legs,
    _load_ownership,
    _load_task,
    _make_task,
    _release_audits,
    _runner,
    _seed_account,
    _seed_attempt,
    _seed_ownership,
)
from ._manual_close_runner_support import (
    runner_db as runner_db,
)

pytestmark = pytest.mark.db

TASK_CONTRACT = "rb2701"
POSITION_ROWS = [
    {
        "InstrumentID": TASK_CONTRACT,
        "PosiDirection": "2",
        "Position": "2",
        "TodayPosition": "0",
        "YdPosition": "2",
    }
]


@pytest.mark.parametrize(
    ("status", "lease_owner"),
    [
        ("CANCELLED", "test-runner"),
        ("RUNNING", "other-runner"),
    ],
)
async def test_cancelled_or_stolen_task_does_not_create_attempt(
    runner_db: Database,
    status: str,
    lease_owner: str,
) -> None:
    """取消任务/租约丢失后不得再创建 attempt，更不得向柜台报单。"""
    db = runner_db
    account_id = await _seed_account(db)
    task_pk, _task_id, leg_ids = await _make_task(
        db,
        account_id,
        legs=[("CLOSE_YESTERDAY", "2")],
        status="RUNNING",
        lease_owner="test-runner",
    )
    async with db.session() as session:
        await session.execute(
            update(ManualCloseTask).where(ManualCloseTask.id == task_pk).values(status=status, lease_owner=lease_owner)
        )
    executor = FakeExecutor(db, behavior="fill")
    clock = FakeClock()
    runner = _runner({account_id: FakeSession(executor, FakeGateway())}, clock)
    task, legs = await runner._load(task_pk)
    assert task.status == status

    await runner._submit_attempt(task, legs[0], Decimal("2"), tick=None, now=clock())

    assert executor.calls == []
    assert await _count(db, ManualCloseAttempt) == 0
    assert await _count(db, Order) == 0
    stored = await _load_task(db, task_pk)
    assert stored.status == status
    assert stored.attempt_count == 0
    stored_legs = await _load_legs(db, task_pk)
    assert stored_legs[0].status == "PLANNED"
    assert stored_legs[0].current_attempt_no == 0


async def test_completed_flat_releases_ownership_and_audits(
    runner_db: Database,
) -> None:
    """F-10 完成 + 柜台 flat + active ownership → 释放并写审计（同任务事务）。"""
    db = runner_db
    account_id = await _seed_account(db)
    ownership_pk = await _seed_ownership(db, account_id, remaining="2")
    task_pk, task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)
    clock = FakeClock()

    assert await _runner({account_id: FakeSession(executor, gateway)}, clock).run_once() == 1

    task = await _load_task(db, task_pk)
    assert task.status == "COMPLETED"
    assert task.result_remaining is not None
    assert Decimal(task.result_remaining) == ZERO

    row = await _load_ownership(db, ownership_pk)
    assert row.released_at is not None
    assert row.release_reason == "FLAT"
    assert Decimal(row.remaining_qty) == ZERO
    assert Decimal(row.reserved_qty) == ZERO

    assert await _release_audits(db) == [
        {
            "task_id": task_id,
            "account_id": account_id,
            "symbol": "rb",
            "contract": TASK_CONTRACT,
            "direction": "LONG",
            "task_contract": TASK_CONTRACT,
            "task_position_direction": "LONG",
            "instance_id": "si-ownership",
            "old_remaining": "2",
            "old_reserved": "0",
            "reason": "FLAT",
        }
    ]


async def test_completed_with_broker_position_still_open_does_not_release(
    runner_db: Database,
) -> None:
    """任务计划量已成交但柜台仍有仓（其它来源）→ 完成但不释放 ownership。"""
    db = runner_db
    account_id = await _seed_account(db)
    ownership_pk = await _seed_ownership(db, account_id, remaining="2")
    task_pk, _task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "1")])
    gateway = FakeGateway()  # 初始柜台 2 手，本次只平 1 手
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)
    clock = FakeClock()

    assert await _runner({account_id: FakeSession(executor, gateway)}, clock).run_once() == 1

    task = await _load_task(db, task_pk)
    assert task.status == "COMPLETED"
    assert task.result_remaining is not None
    assert Decimal(task.result_remaining) == Decimal("1")

    row = await _load_ownership(db, ownership_pk)
    assert row.released_at is None
    assert row.release_reason is None
    assert Decimal(row.remaining_qty) == Decimal("2")
    assert await _release_audits(db) == []


async def test_completed_does_not_release_other_contract(
    runner_db: Database,
) -> None:
    """S-1：同账号/品种但合约不同 → flat 完成不得释放该行归属。"""
    db = runner_db
    account_id = await _seed_account(db)
    other_contract_pk = await _seed_ownership(
        db,
        account_id,
        contract="rb2705",
        instance_id="si-other-contract",
        remaining="2",
    )
    task_pk, _task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)
    clock = FakeClock()

    assert await _runner({account_id: FakeSession(executor, gateway)}, clock).run_once() == 1

    task = await _load_task(db, task_pk)
    assert task.status == "COMPLETED"
    assert task.result_remaining is not None
    assert Decimal(task.result_remaining) == ZERO

    row = await _load_ownership(db, other_contract_pk)
    assert row.released_at is None
    assert row.release_reason is None
    assert Decimal(row.remaining_qty) == Decimal("2")
    assert await _release_audits(db) == []


async def test_completed_does_not_release_other_direction(
    runner_db: Database,
) -> None:
    """S-1：同账号/品种/合约但持仓方向不同 → flat 完成不得释放该行归属。"""
    db = runner_db
    account_id = await _seed_account(db)
    other_direction_pk = await _seed_ownership(
        db,
        account_id,
        direction="SHORT",
        instance_id="si-other-direction",
        remaining="2",
    )
    task_pk, _task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)
    clock = FakeClock()

    assert await _runner({account_id: FakeSession(executor, gateway)}, clock).run_once() == 1

    task = await _load_task(db, task_pk)
    assert task.status == "COMPLETED"
    assert task.result_remaining is not None
    assert Decimal(task.result_remaining) == ZERO

    row = await _load_ownership(db, other_direction_pk)
    assert row.released_at is None
    assert row.release_reason is None
    assert Decimal(row.remaining_qty) == Decimal("2")
    assert await _release_audits(db) == []


async def test_completed_does_not_release_rolling_ownership(
    runner_db: Database,
) -> None:
    """S-2：rolling_plan_id 非空（换月执行中）→ 完成不得按 FLAT 释放。"""
    db = runner_db
    account_id = await _seed_account(db)
    rolling_pk = await _seed_ownership(
        db,
        account_id,
        instance_id="si-rolling",
        remaining="2",
        rolling_plan_id="roll-0001",
    )
    task_pk, _task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)
    clock = FakeClock()

    assert await _runner({account_id: FakeSession(executor, gateway)}, clock).run_once() == 1

    task = await _load_task(db, task_pk)
    assert task.status == "COMPLETED"
    assert task.result_remaining is not None
    assert Decimal(task.result_remaining) == ZERO

    row = await _load_ownership(db, rolling_pk)
    assert row.released_at is None
    assert row.release_reason is None
    assert row.rolling_plan_id == "roll-0001"
    assert Decimal(row.remaining_qty) == Decimal("2")
    assert await _release_audits(db) == []


async def test_completed_skips_reserved_placeholder(
    runner_db: Database,
) -> None:
    """C5 保护：reserved_qty>0 的纯占位行不得被 flat 释放。"""
    db = runner_db
    account_id = await _seed_account(db)
    placeholder_pk = await _seed_ownership(
        db,
        account_id,
        instance_id="si-placeholder",
        remaining="0",
        reserved="2",
    )
    task_pk, _task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)
    clock = FakeClock()

    assert await _runner({account_id: FakeSession(executor, gateway)}, clock).run_once() == 1

    task = await _load_task(db, task_pk)
    assert task.status == "COMPLETED"
    assert task.result_remaining is not None
    assert Decimal(task.result_remaining) == ZERO

    row = await _load_ownership(db, placeholder_pk)
    assert row.released_at is None
    assert row.release_reason is None
    assert Decimal(row.remaining_qty) == ZERO
    assert Decimal(row.reserved_qty) == Decimal("2")
    assert await _release_audits(db) == []


async def test_completed_without_active_ownership_is_noop(
    runner_db: Database,
) -> None:
    """无 active ownership → 完成流程正常，不写释放审计。"""
    db = runner_db
    account_id = await _seed_account(db)
    task_pk, _task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)
    clock = FakeClock()

    assert await _runner({account_id: FakeSession(executor, gateway)}, clock).run_once() == 1

    task = await _load_task(db, task_pk)
    assert task.status == "COMPLETED"
    assert await _count(db, StrategyPositionOwnership) == 0
    assert await _release_audits(db) == []


async def test_release_scoped_to_task_account_and_symbol(
    runner_db: Database,
) -> None:
    """只释放任务所属账号+品种；其他账号/其他品种的 active ownership 不动。"""
    db = runner_db
    account_a = await _seed_account(db)
    account_b = await _seed_account(db)
    own_target = await _seed_ownership(db, account_a, symbol="rb", remaining="2")
    own_other_symbol = await _seed_ownership(
        db,
        account_a,
        symbol="cu",
        contract="cu2701",
        instance_id="si-cu",
        remaining="1",
    )
    own_other_account = await _seed_ownership(
        db,
        account_b,
        symbol="rb",
        instance_id="si-other-account",
        remaining="3",
    )
    task_pk, task_id, _legs = await _make_task(db, account_a, legs=[("CLOSE_YESTERDAY", "2")])
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)
    clock = FakeClock()

    assert await _runner({account_a: FakeSession(executor, gateway)}, clock).run_once() == 1

    assert (await _load_task(db, task_pk)).status == "COMPLETED"

    released = await _load_ownership(db, own_target)
    assert released.released_at is not None
    assert released.release_reason == "FLAT"

    untouched_symbol = await _load_ownership(db, own_other_symbol)
    assert untouched_symbol.released_at is None
    assert Decimal(untouched_symbol.remaining_qty) == Decimal("1")

    untouched_account = await _load_ownership(db, own_other_account)
    assert untouched_account.released_at is None
    assert Decimal(untouched_account.remaining_qty) == Decimal("3")

    audits = await _release_audits(db)
    assert len(audits) == 1
    assert audits[0]["task_id"] == task_id
    assert audits[0]["account_id"] == account_a
    assert audits[0]["symbol"] == "rb"


async def test_repeated_completion_does_not_release_or_audit_again(
    runner_db: Database,
) -> None:
    """重复完成（任务已 COMPLETED）幂等：不重复释放、不重复审计。"""
    db = runner_db
    account_id = await _seed_account(db)
    ownership_pk = await _seed_ownership(db, account_id, remaining="2")
    task_pk, _task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)
    clock = FakeClock()
    runner = _runner({account_id: FakeSession(executor, gateway)}, clock)

    assert await runner.run_once() == 1
    assert (await _load_task(db, task_pk)).status == "COMPLETED"
    assert len(await _release_audits(db)) == 1

    clock.advance(timedelta(seconds=1))
    assert await runner.run_once() == 0

    task = await _load_task(db, task_pk)
    legs = await _load_legs(db, task_pk)
    await runner._finish(
        task,
        legs,
        "COMPLETED",
        code="COMPLETED",
        error=None,
        now=clock(),
        position=RealtimePosition(total=ZERO, today=ZERO, yesterday=ZERO),
    )

    row = await _load_ownership(db, ownership_pk)
    assert row.released_at is not None
    assert len(await _release_audits(db)) == 1


async def test_late_fill_completion_confirms_realtime_flat_before_release(
    runner_db: Database,
) -> None:
    """迟到成交（本地投影已满、position=None）也必须实时确认 flat 才释放。"""
    db = runner_db
    account_id = await _seed_account(db)
    ownership_pk = await _seed_ownership(db, account_id, remaining="2")
    task_pk, task_id, leg_ids = await _make_task(
        db,
        account_id,
        legs=[("CLOSE_YESTERDAY", "2")],
        status="RETRY_WAIT",
    )
    await _seed_attempt(
        db,
        account_id=account_id,
        task_pk=task_pk,
        leg_pk=leg_ids[0],
        task_id=task_id,
        leg_no=1,
        status="SUBMITTED",
        order_status="FILLED",
        filled=Decimal("2"),
    )
    gateway = FakeGateway(positions=[])  # 柜台已 flat
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)
    clock = FakeClock()
    runner = _runner({account_id: FakeSession(executor, gateway)}, clock)

    assert await runner.run_once() == 1

    task = await _load_task(db, task_pk)
    assert task.status == "COMPLETED"
    assert executor.calls == []

    row = await _load_ownership(db, ownership_pk)
    assert row.released_at is not None
    assert row.release_reason == "FLAT"
    assert len(await _release_audits(db)) == 1


async def test_completion_without_realtime_position_raises_and_keeps_running(
    runner_db: Database,
) -> None:
    """拿不到实时柜台持仓时不得完成（任务保持 RUNNING，等下一轮重试）。"""
    db = runner_db
    account_id = await _seed_account(db)
    task_pk, _task_id, _legs = await _make_task(
        db,
        account_id,
        legs=[("CLOSE_YESTERDAY", "2")],
        status="RUNNING",
        lease_owner="test-runner",
    )
    task = await _load_task(db, task_pk)
    legs = await _load_legs(db, task_pk)
    runner = _runner({}, FakeClock())  # 无会话 → 实时持仓不可得

    with pytest.raises(runner_module.CompletionRequiresRealtimePosition):
        await runner._finish(
            task,
            legs,
            "COMPLETED",
            code="COMPLETED",
            error=None,
            now=datetime.now(UTC),
            position=None,
        )

    stored = await _load_task(db, task_pk)
    assert stored.status == "RUNNING"
    assert stored.completed_at is None
