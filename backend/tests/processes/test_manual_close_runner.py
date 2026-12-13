"""F-10 B 人工平仓执行器：领取/租约/attempt/预算/恢复/外部撤单。

真实 PostgreSQL（``db`` fixture，库名必须含 ``_test``）+ fake 网关/执行器；
不连 CTP、不碰正式库、不触发任何撤单接口。

覆盖：
- 租约领取与过期恢复、未过期租约不可抢占；
- 5 次真实失败 / 30 分钟纯 WAIT 预算；
- 部分成交后新 attempt、累计成交不超计划；
- 部分成交 + 用户/外部撤单视为接管，不重报剩余量；
- 同一 attempt 同键重投不产生第二笔委托；
- 对账失败但实时持仓成功时只减仓放行（runner 不要求 reconciled）；
- 撤单来源辨识（INV-F10-24）：用户/外部撤单接管不重报，执行器自身追价撤单可重试；
- 取消任务/租约丢失竞态不创建新 attempt；NULL signal_id 的外部减仓单必须让路。

``_on_filled`` 回调在本文件中用 async fake 断言成交后即时快照触发点。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest

from futures_trading.common.settings import settings
from futures_trading.common.types import ZERO
from futures_trading.trading.application.execution import manual_close_runner as runner_module
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    Order,
    RiskEvent,
)

from ._manual_close_runner_support import (
    FakeClock,
    FakeExecutor,
    FakeGateway,
    FakeSession,
    _count,
    _load_attempts,
    _load_legs,
    _load_task,
    _make_task,
    _runner,
    _seed_account,
    _seed_attempt,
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


async def test_fill_completes_and_triggers_snapshot_callback(
    runner_db: Database,
) -> None:
    """对账未通过（B 口径）但实时持仓成功 → 只减仓成交并完成。"""
    db = runner_db
    account_id = await _seed_account(db)
    task_pk, _task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)
    session = FakeSession(executor, gateway, reconciled=False)
    filled_callbacks: list[int] = []

    async def _on_filled(account: int) -> None:
        filled_callbacks.append(account)

    clock = FakeClock()
    assert await _runner({account_id: session}, clock, on_filled=_on_filled).run_once() == 1

    task = await _load_task(db, task_pk)
    assert task.status == "COMPLETED"
    assert Decimal(task.total_filled) == Decimal("2")
    assert task.result_remaining is not None
    assert Decimal(task.result_remaining) == ZERO
    assert task.result_remaining_source == "BROKER_REALTIME"
    attempts = await _load_attempts(db, task_pk)
    assert len(attempts) == 1
    assert attempts[0].status == "FILLED"
    assert attempts[0].submitted_at is not None
    assert executor.calls and executor.calls[0].account_id == account_id
    assert filled_callbacks == [account_id]
    assert executor.cancel_calls == []
    assert (
        await _count(
            db,
            AuditLog,
            AuditLog.action == "manual_close.task.completed",
        )
        == 1
    )


async def test_retryable_failure_budget_is_five_then_manual_required(
    runner_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = runner_db
    account_id = await _seed_account(db)
    task_pk, _task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    executor = FakeExecutor(db, behavior="raise_before_submit")
    session = FakeSession(executor, FakeGateway())
    clock = FakeClock()
    monkeypatch.setattr(settings, "manual_close_retry_backoff_seconds", (1,))
    runner = _runner({account_id: session}, clock)

    for expected in range(1, 6):
        assert await runner.run_once() == 1
        task = await _load_task(db, task_pk)
        assert task.retryable_failure_count == expected
        if expected < 5:
            assert task.status == "RETRY_WAIT"
            # SUBMITTING/ACTIVE 也必须随任务转 RETRY_WAIT（不再长期悬空）。
            legs = await _load_legs(db, task_pk)
            assert legs[0].status == "RETRY_WAIT"
            assert task.next_retry_at is not None
            clock.now = task.next_retry_at + timedelta(seconds=1)

    task = await _load_task(db, task_pk)
    assert task.status == "MANUAL_REQUIRED"
    assert task.last_error_code == "RETRY_EXHAUSTED"
    assert len(executor.calls) == 5
    assert executor.cancel_calls == []
    # 终态后不再自动报单（无第 6 次）。
    assert await runner.run_once() == 0
    assert len(executor.calls) == 5
    assert (
        await _count(
            db,
            RiskEvent,
            RiskEvent.rule == runner_module.RISK_MANUAL_REQUIRED,
        )
        >= 1
    )


async def test_pure_wait_does_not_consume_failures_but_deadline_does(
    runner_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """纯 WAIT 不计失败；30 分钟到点转 MANUAL_REQUIRED。"""
    db = runner_db
    account_id = await _seed_account(db)
    task_pk, _task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    clock = FakeClock()
    monkeypatch.setattr(settings, "manual_close_wait_backoff_seconds", (1,))
    runner = _runner({}, clock)  # 无会话 → WAIT

    for _ in range(10):
        await runner.run_once()
        task = await _load_task(db, task_pk)
        if task.status == "MANUAL_REQUIRED":
            break
        clock.advance(timedelta(minutes=5))

    task = await _load_task(db, task_pk)
    assert task.status == "MANUAL_REQUIRED"
    assert task.last_error_code == "DEADLINE_EXCEEDED"
    assert task.retryable_failure_count == 0
    assert task.wait_round_count > 0
    assert await _count(db, RiskEvent, RiskEvent.rule == runner_module.RISK_TIMEOUT) == 1


async def test_partial_fill_retries_remaining_with_new_attempt(
    runner_db: Database,
) -> None:
    """部分成交 + 执行器自身追价撤单 → 剩余量正常进入下一 attempt。"""
    db = runner_db
    account_id = await _seed_account(db)
    task_pk, _task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="partial_executor_cancel", gateway=gateway)
    session = FakeSession(executor, gateway)
    clock = FakeClock()
    runner = _runner({account_id: session}, clock)

    await runner.run_once()
    task = await _load_task(db, task_pk)
    assert task.status == "RETRY_WAIT"
    first = await _load_attempts(db, task_pk)
    assert len(first) == 1 and first[0].status == "PARTIAL"
    first_key = first[0].idempotency_key
    assert Decimal(task.total_filled) == Decimal("1")

    assert task.next_retry_at is not None
    clock.now = task.next_retry_at + timedelta(seconds=1)
    await runner.run_once()

    task = await _load_task(db, task_pk)
    attempts = await _load_attempts(db, task_pk)
    assert task.status == "COMPLETED"
    assert len(attempts) == 2
    assert attempts[0].idempotency_key != attempts[1].idempotency_key
    assert first_key == attempts[0].idempotency_key
    assert Decimal(task.total_filled) == Decimal("2")
    assert Decimal(task.total_filled) <= Decimal(task.total_planned)
    assert len(executor.calls) == 2
    # 第二次只报剩余 1 手，不重报已成交部分。
    assert Decimal(executor.calls[1].quantity) == Decimal("1")


async def test_partial_fill_user_cancel_supersedes_without_retry(
    runner_db: Database,
) -> None:
    """部分成交 + 用户撤单审计 → 外部接管，不重报剩余量。"""
    db = runner_db
    account_id = await _seed_account(db)
    task_pk, _task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="partial_system_cancel", gateway=gateway)
    session = FakeSession(executor, gateway)
    clock = FakeClock()
    runner = _runner({account_id: session}, clock)

    assert await runner.run_once() == 1

    task = await _load_task(db, task_pk)
    assert task.status == "MANUAL_REQUIRED"
    assert task.last_error_code == "SUPERSEDED_BY_EXTERNAL_CANCEL"
    assert task.retryable_failure_count == 0
    assert Decimal(task.total_filled) == Decimal("1")
    assert task.result_remaining is not None
    assert Decimal(task.result_remaining) == Decimal("1")
    attempts = await _load_attempts(db, task_pk)
    assert len(attempts) == 1
    assert attempts[0].status == "REJECTED"
    assert attempts[0].filled_quantity == Decimal("1")
    assert attempts[0].error_code == "SUPERSEDED_BY_EXTERNAL_CANCEL"
    assert len(executor.calls) == 1
    assert await _count(db, RiskEvent, RiskEvent.rule == runner_module.RISK_SUPERSEDED) == 1
    # 终态后再次推进不会产生新委托（剩余量由用户自行处理）。
    assert await runner.run_once() == 0
    assert len(executor.calls) == 1
    assert await _count(db, Order) == 1


async def test_partial_fill_external_cancel_without_audit_supersedes(
    runner_db: Database,
) -> None:
    """部分成交 + 无标记外部撤单 → 视为接管，不重报剩余量。"""
    db = runner_db
    account_id = await _seed_account(db)
    task_pk, _task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="partial_external_cancel", gateway=gateway)
    session = FakeSession(executor, gateway)
    clock = FakeClock()
    runner = _runner({account_id: session}, clock)

    assert await runner.run_once() == 1

    task = await _load_task(db, task_pk)
    assert task.status == "MANUAL_REQUIRED"
    assert task.last_error_code == "SUPERSEDED_BY_EXTERNAL_CANCEL"
    assert task.retryable_failure_count == 0
    assert Decimal(task.total_filled) == Decimal("1")
    attempts = await _load_attempts(db, task_pk)
    assert len(attempts) == 1
    assert attempts[0].status == "REJECTED"
    assert attempts[0].filled_quantity == Decimal("1")
    assert attempts[0].error_code == "SUPERSEDED_BY_EXTERNAL_CANCEL"
    assert len(executor.calls) == 1
    assert await _count(db, RiskEvent, RiskEvent.rule == runner_module.RISK_SUPERSEDED) == 1
    assert await runner.run_once() == 0
    assert len(executor.calls) == 1
    assert await _count(db, Order) == 1


async def test_unresolved_attempt_same_key_is_not_resubmitted(
    runner_db: Database,
) -> None:
    db = runner_db
    account_id = await _seed_account(db)
    task_pk, task_id, leg_ids = await _make_task(
        db,
        account_id,
        legs=[("CLOSE_YESTERDAY", "2")],
        status="RETRY_WAIT",
    )
    # 订单行 created_at 比 attempt 早 1s：覆盖 created_at 边界（同一时钟/
    # 事务刷写差异不得漏查本 attempt 的订单）。
    attempt_time = datetime.now(UTC)
    await _seed_attempt(
        db,
        account_id=account_id,
        task_pk=task_pk,
        leg_pk=leg_ids[0],
        task_id=task_id,
        leg_no=1,
        status="SUBMITTED",
        order_status="SUBMITTED",
        attempt_created_at=attempt_time,
        order_created_at=attempt_time - timedelta(seconds=1),
    )
    executor = FakeExecutor(db, behavior="fill")
    session = FakeSession(executor, FakeGateway())
    clock = FakeClock()

    assert await _runner({account_id: session}, clock).run_once() == 1

    task = await _load_task(db, task_pk)
    assert task.status == "RETRY_WAIT"
    assert task.last_error_code == "ORDER_UNKNOWN"
    attempts = await _load_attempts(db, task_pk)
    assert len(attempts) == 1
    assert executor.calls == []
    assert await _count(db, Order) == 1


async def test_expired_lease_recovers_without_new_order(
    runner_db: Database,
) -> None:
    """网关崩溃恢复：租约过期后领取；未决 attempt 不重复报单。"""
    db = runner_db
    account_id = await _seed_account(db)
    task_pk, task_id, leg_ids = await _make_task(
        db,
        account_id,
        legs=[("CLOSE_YESTERDAY", "2")],
        status="RUNNING",
        lease_owner="dead-gateway",
        lease_expires_at=datetime.now(UTC) - timedelta(minutes=5),
    )
    await _seed_attempt(
        db,
        account_id=account_id,
        task_pk=task_pk,
        leg_pk=leg_ids[0],
        task_id=task_id,
        leg_no=1,
        status="PUBLISHING",
        order_status="PENDING",
    )
    executor = FakeExecutor(db, behavior="fill")
    session = FakeSession(executor, FakeGateway())
    clock = FakeClock()

    assert await _runner({account_id: session}, clock).run_once() == 1

    task = await _load_task(db, task_pk)
    assert task.last_error_code == "ORDER_UNKNOWN"
    attempts = await _load_attempts(db, task_pk)
    assert len(attempts) == 1
    assert attempts[0].status == "SUBMITTED"
    assert executor.calls == []
    assert await _count(db, AuditLog, AuditLog.action == "manual_close.task.recovered") == 1


async def test_live_lease_is_not_stolen(runner_db: Database) -> None:
    db = runner_db
    account_id = await _seed_account(db)
    task_pk, _task_id, _legs = await _make_task(
        db,
        account_id,
        legs=[("CLOSE_YESTERDAY", "2")],
        status="RUNNING",
        lease_owner="live-gateway",
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    executor = FakeExecutor(db, behavior="fill")
    session = FakeSession(executor, FakeGateway())
    clock = FakeClock()

    assert await _runner({account_id: session}, clock).run_once() == 0
    task = await _load_task(db, task_pk)
    assert task.lease_owner == "live-gateway"
    assert executor.calls == []


async def test_external_cancel_supersedes_without_retry(runner_db: Database) -> None:
    """用户撤单审计 → 视为外部接管：转人工、不重报、不自动撤单。"""
    db = runner_db
    account_id = await _seed_account(db)
    task_pk, _task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    executor = FakeExecutor(db, behavior="zero_cancel")
    session = FakeSession(executor, FakeGateway())
    clock = FakeClock()
    runner = _runner({account_id: session}, clock)

    assert await runner.run_once() == 1

    task = await _load_task(db, task_pk)
    assert task.status == "MANUAL_REQUIRED"
    assert task.last_error_code == "SUPERSEDED_BY_EXTERNAL_CANCEL"
    attempts = await _load_attempts(db, task_pk)
    assert len(attempts) == 1 and attempts[0].status == "REJECTED"
    assert attempts[0].error_code == "SUPERSEDED_BY_EXTERNAL_CANCEL"
    assert len(executor.calls) == 1
    assert executor.cancel_calls == []
    assert await _count(db, RiskEvent, RiskEvent.rule == runner_module.RISK_SUPERSEDED) == 1
    # 终态后再次推进不会产生新委托（遗留挂单由用户自行处理）。
    assert await runner.run_once() == 0
    assert len(executor.calls) == 1
    assert await _count(db, Order) == 1


async def test_executor_self_cancel_retries_with_new_attempt(
    runner_db: Database,
) -> None:
    """执行器自身追价撤单（order.cancel.executor）→ 零成交可正常重试。

    INV-F10-24 只禁止把“用户/外部撤单”当重试依据；执行器追价未成交后的
    撤单是正常执行过程，必须允许下一 attempt 用新幂等键继续平仓。
    """
    db = runner_db
    account_id = await _seed_account(db)
    task_pk, _task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    gateway = FakeGateway()
    sessions: dict[int, Any] = {
        account_id: FakeSession(
            FakeExecutor(db, behavior="zero_executor_cancel", gateway=gateway),
            gateway,
        )
    }
    clock = FakeClock()
    runner = _runner(sessions, clock)

    assert await runner.run_once() == 1

    task = await _load_task(db, task_pk)
    assert task.status == "RETRY_WAIT"
    assert task.last_error_code == "ORDER_REJECTED"
    assert task.retryable_failure_count == 1
    attempts = await _load_attempts(db, task_pk)
    assert len(attempts) == 1
    assert attempts[0].status == "REJECTED"
    assert attempts[0].error_code == "ORDER_REJECTED"

    # 下一轮（模拟执行器重新报价并成交）必须创建新 attempt、新幂等键。
    sessions[account_id] = FakeSession(FakeExecutor(db, behavior="fill", gateway=gateway), gateway)
    assert task.next_retry_at is not None
    clock.now = task.next_retry_at + timedelta(seconds=1)
    assert await runner.run_once() == 1

    task = await _load_task(db, task_pk)
    attempts = await _load_attempts(db, task_pk)
    assert task.status == "COMPLETED"
    assert len(attempts) == 2
    assert attempts[0].idempotency_key != attempts[1].idempotency_key
    assert Decimal(task.total_filled) == Decimal("2")


async def test_external_terminal_cancel_without_audit_supersedes_without_retry(
    runner_db: Database,
) -> None:
    """外部终端/柜台撤单（无系统/执行器标记）→ 视为接管，不重报。"""
    db = runner_db
    account_id = await _seed_account(db)
    task_pk, _task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    executor = FakeExecutor(db, behavior="zero_external_cancel")
    session = FakeSession(executor, FakeGateway())
    clock = FakeClock()
    runner = _runner({account_id: session}, clock)

    assert await runner.run_once() == 1

    task = await _load_task(db, task_pk)
    assert task.status == "MANUAL_REQUIRED"
    assert task.last_error_code == "SUPERSEDED_BY_EXTERNAL_CANCEL"
    assert task.retryable_failure_count == 0
    attempts = await _load_attempts(db, task_pk)
    assert len(attempts) == 1 and attempts[0].status == "REJECTED"
    assert attempts[0].error_code == "SUPERSEDED_BY_EXTERNAL_CANCEL"
    assert len(executor.calls) == 1
    # 终态后再次推进不会产生新委托。
    assert await runner.run_once() == 0
    assert len(executor.calls) == 1
    assert await _count(db, Order) == 1


async def test_overlap_treats_null_signal_order_as_other_reduction(
    runner_db: Database,
) -> None:
    """signal_id 为 NULL 的外部/对账补拉减仓单也必须让路（NOT IN 对 NULL 失效）。"""
    db = runner_db
    account_id = await _seed_account(db)
    task_pk, _task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    now = datetime.now(UTC)
    async with db.session() as session:
        session.add(
            Order(
                order_id=f"external-{uuid4().hex[:12]}",
                idempotency_key=f"external-{uuid4().hex[:12]}",
                account_id=account_id,
                instance_id="external",
                signal_id=None,
                contract=TASK_CONTRACT,
                symbol="rb",
                direction="SHORT",
                offset="CLOSE_YESTERDAY",
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal("2999"),
                status="SUBMITTED",
                filled_quantity=ZERO,
                order_ref="2",
                created_at=now,
                updated_at=now,
            )
        )
    executor = FakeExecutor(db, behavior="fill")
    clock = FakeClock()
    runner = _runner({account_id: FakeSession(executor, FakeGateway())}, clock)

    assert await runner.run_once() == 1

    task = await _load_task(db, task_pk)
    assert task.status == "RETRY_WAIT"
    assert task.last_error_code == "POSITION_OVERLAP"
    assert executor.calls == []
    assert await _count(db, Order) == 1
    assert await _count(db, RiskEvent, RiskEvent.rule == runner_module.RISK_OVERLAP) == 1
