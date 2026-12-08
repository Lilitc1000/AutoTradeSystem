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
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import func, select, update

from futures_trading.common.market_data_dto import Tick
from futures_trading.common.order_dto import OrderCommand
from futures_trading.common.settings import settings
from futures_trading.common.types import ZERO, Price, Quantity
from futures_trading.trading.application.execution import manual_close_runner as runner_module
from futures_trading.trading.application.execution import order_projection as order_projection_module
from futures_trading.trading.application.execution import reconciliation_service as reconciliation_service_module
from futures_trading.trading.application.execution.manual_close_runner import (
    ManualCloseRunner,
    RealtimePosition,
)
from futures_trading.trading.application.execution.order_projection import (
    RESERVATION_REASON,
    command_reservation_record,
    persist_order_record,
)
from futures_trading.trading.application.risk_protection import order_service as po_service
from futures_trading.trading.domain.model.order import Direction, Offset, PriceType
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    ManualCloseAttempt,
    ManualCloseLeg,
    ManualCloseTask,
    Order,
    ProtectiveOrder,
    RiskEvent,
    RollPlan,
    StrategyPositionOwnership,
    TradeAccount,
    WebUser,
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


class FakeClock:
    """可手动推进的时钟（runner 的 claim/deadline 统一使用同一来源）。"""

    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


class FakeGateway:
    def __init__(
        self,
        *,
        positions: list[dict[str, Any]] | None = None,
        ready: bool = True,
        fail: bool = False,
    ) -> None:
        self.positions = POSITION_ROWS if positions is None else positions
        self.ready = ready
        self.fail = fail

    def position_snapshot(self) -> list[dict[str, Any]]:
        if self.fail:
            raise RuntimeError("position query failed")
        return list(self.positions)

    def account_snapshot(self) -> dict[str, Any]:
        return {"Balance": "100000"}


class FakeExecutor:
    """最小执行器：按行为写订单投影，并记录是否被调用/撤单。"""

    def __init__(
        self,
        db: Database,
        *,
        behavior: str = "fill",
        gateway: FakeGateway | None = None,
    ) -> None:
        self._db = db
        self._behavior = behavior
        self._gateway = gateway
        self.calls: list[OrderCommand] = []
        self.cancel_calls: list[tuple[Any, ...]] = []
        self._submitted: set[str] = set()

    def _consume_position(self, filled: Decimal) -> None:
        """模拟柜台成交后持仓减少（供 runner 终态实时查询）。"""
        if self._gateway is None or filled <= ZERO or not self._gateway.positions:
            return
        row = dict(self._gateway.positions[0])
        position = max(Decimal(str(row.get("Position", "0"))) - filled, ZERO)
        yesterday = max(Decimal(str(row.get("YdPosition", "0"))) - filled, ZERO)
        if position <= ZERO:
            self._gateway.positions = []
            return
        row["Position"] = str(position)
        row["TodayPosition"] = str(
            max(Decimal(str(row.get("TodayPosition", "0"))) - filled, ZERO)
        )
        row["YdPosition"] = str(yesterday)
        self._gateway.positions = [row]

    async def _persist(
        self,
        command: OrderCommand,
        *,
        status: str,
        filled: Decimal,
        cancel_audit: str | None = None,
    ) -> None:
        record = command_reservation_record(command)
        record.update(
            {
                "status": status,
                "filled_quantity": str(filled),
                "order_ref": "1" if status != "PENDING" else None,
            }
        )
        await persist_order_record(record)
        if cancel_audit is not None:
            async with self._db.session() as session:
                session.add(
                    AuditLog(
                        action=(
                            "order.cancel.request"
                            if cancel_audit == "system"
                            else "order.cancel.executor"
                        ),
                        actor=(
                            "manual-user" if cancel_audit == "system" else "trade_gateway"
                        ),
                        detail={"order_id": record["order_id"], "result": "requested"},
                    )
                )

    async def execute(
        self,
        command: OrderCommand,
        tick: Tick | None = None,  # noqa: ARG002 - 对齐执行器协议签名
    ) -> Any:
        self.calls.append(command)
        if self._behavior == "raise_before_submit":
            raise RuntimeError("submit boom")
        self._submitted.add(command.idempotency_key)
        if self._behavior == "fill":
            filled = Decimal(command.quantity)
            await self._persist(command, status="FILLED", filled=filled)
            self._consume_position(filled)
            return SimpleNamespace(filled=filled)
        if self._behavior in (
            "partial_executor_cancel",
            "partial_system_cancel",
            "partial_external_cancel",
        ):
            # 执行器追价轮结束会撤掉原单：终态是 CANCELLED 且保留已成交量
            # （PARTIAL 只是过渡状态，runner 只把 FINAL_ORDER_STATUSES 视为终结）。
            filled = min(Decimal("1"), Decimal(command.quantity))
            cancel_audit = {
                "partial_executor_cancel": "executor",
                "partial_system_cancel": "system",
                "partial_external_cancel": None,
            }[self._behavior]
            await self._persist(
                command,
                status="CANCELLED",
                filled=filled,
                cancel_audit=cancel_audit,
            )
            self._consume_position(filled)
            return SimpleNamespace(filled=filled)
        if self._behavior == "zero_cancel":
            await self._persist(
                command,
                status="CANCELLED",
                filled=ZERO,
                cancel_audit="system",
            )
            return SimpleNamespace(filled=ZERO)
        if self._behavior == "zero_executor_cancel":
            # 执行器自身追价撤单：CANCELLED 零成交 + order.cancel.executor 标记。
            await self._persist(
                command,
                status="CANCELLED",
                filled=ZERO,
                cancel_audit="executor",
            )
            return SimpleNamespace(filled=ZERO)
        if self._behavior == "zero_external_cancel":
            # 外部终端/柜台撤单：无系统撤单审计、无执行器标记。
            await self._persist(command, status="CANCELLED", filled=ZERO)
            return SimpleNamespace(filled=ZERO)
        raise AssertionError(f"未知行为: {self._behavior}")

    def has_submitted(self, idempotency_key: str) -> bool:
        return idempotency_key in self._submitted

    def cancel(self, *args: Any) -> None:
        """runner 不得调用撤单；调用即失败。"""
        self.cancel_calls.append(args)
        raise AssertionError("人工平仓执行器不得自动撤单")


class FakeSession:
    def __init__(
        self,
        executor: FakeExecutor,
        gateway: FakeGateway,
        *,
        reconciled: bool = True,
    ) -> None:
        self.executor = executor
        self.gateway = gateway
        self.active = True
        self.reconciled = reconciled
        self.resync_complete = True


@pytest.fixture
async def runner_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    """runner 与出口占位共用同一个测试库；不触碰真实 Redis/CTP。"""
    monkeypatch.setattr(runner_module, "database", db)
    monkeypatch.setattr(order_projection_module, "database", db)
    return db


async def _seed_account(db: Database) -> int:
    async with db.session() as session:
        account = TradeAccount(
            owner_id=None,
            name=f"mc-runner-{uuid4().hex[:8]}",
            broker_id="9999",
            environment="SIM",
            user_id=f"mc-runner-{uuid4().hex[:8]}",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://a",
            trade_front=f"tcp://a-{uuid4().hex[:8]}",
            is_active=True,
        )
        session.add(account)
        await session.flush()
        return int(account.id)


async def _load_task(db: Database, task_pk: int) -> ManualCloseTask:
    async with db.session() as session:
        return (
            await session.execute(
                select(ManualCloseTask).where(ManualCloseTask.id == task_pk)
            )
        ).scalar_one()


async def _load_legs(db: Database, task_pk: int) -> list[ManualCloseLeg]:
    async with db.session() as session:
        return list(
            (
                await session.execute(
                    select(ManualCloseLeg)
                    .where(ManualCloseLeg.task_id == task_pk)
                    .order_by(ManualCloseLeg.leg_no)
                )
            ).scalars()
        )


async def _load_attempts(db: Database, task_pk: int) -> list[ManualCloseAttempt]:
    async with db.session() as session:
        return list(
            (
                await session.execute(
                    select(ManualCloseAttempt)
                    .where(ManualCloseAttempt.task_id == task_pk)
                    .order_by(ManualCloseAttempt.attempt_no)
                )
            ).scalars()
        )


async def _count(db: Database, model: Any, *where: Any) -> int:
    async with db.session() as session:
        stmt = select(func.count()).select_from(model)
        for condition in where:
            stmt = stmt.where(condition)
        return int((await session.execute(stmt)).scalar_one())


async def _make_task(
    db: Database,
    account_id: int,
    *,
    legs: list[tuple[str, str]],
    status: str = "PENDING",
    plan_state: str = "PLANNED",
    deadline_minutes: int = 30,
    lease_owner: str | None = None,
    lease_expires_at: datetime | None = None,
) -> tuple[int, str, list[int]]:
    now = datetime.now(UTC)
    planned = sum((Decimal(qty) for _offset, qty in legs), ZERO)
    async with db.session() as session:
        task = ManualCloseTask(
            task_id=uuid4().hex,
            account_id=account_id,
            owner_id=None,
            actor="runner-test",
            contract=TASK_CONTRACT,
            symbol="rb",
            close_direction="SHORT",
            position_direction="LONG",
            requested_offset="CLOSE",
            requested_quantity=planned or Decimal("2"),
            price_type="LIMIT",
            limit_price=Decimal("3000"),
            status=status,
            plan_state=plan_state,
            total_planned=planned,
            total_filled=ZERO,
            deadline_at=now + timedelta(minutes=deadline_minutes),
            lease_owner=lease_owner,
            lease_expires_at=lease_expires_at,
            created_at=now,
            updated_at=now,
        )
        session.add(task)
        await session.flush()
        leg_ids: list[int] = []
        for index, (offset, quantity) in enumerate(legs, start=1):
            leg = ManualCloseLeg(
                task_id=task.id,
                leg_no=index,
                offset=offset,
                planned_quantity=Decimal(quantity),
                filled_quantity=ZERO,
                status="PLANNED",
                current_attempt_no=0,
            )
            session.add(leg)
            await session.flush()
            leg_ids.append(int(leg.id))
        return int(task.id), task.task_id, leg_ids


async def _seed_attempt(
    db: Database,
    *,
    account_id: int,
    task_pk: int,
    leg_pk: int,
    task_id: str,
    leg_no: int,
    status: str = "SUBMITTED",
    order_status: str = "SUBMITTED",
    filled: Decimal = ZERO,
    attempt_created_at: datetime | None = None,
    order_created_at: datetime | None = None,
) -> tuple[int, str]:
    """预置一个 attempt 与同键订单（模拟重启/上一轮崩溃遗留）。"""
    signal_id = runner_module.leg_signal_id(task_id, leg_no)
    command = OrderCommand(
        instance_id="manual",
        contract=TASK_CONTRACT,
        symbol="rb",
        direction=Direction.SHORT,
        offset=Offset.CLOSE,
        quantity=Quantity(Decimal("2")),
        price_type=PriceType.LIMIT,
        limit_price=Price(Decimal("3000")),
        signal_id=signal_id,
        account_id=account_id,
        round_id="a1",
    )
    record = command_reservation_record(command)
    attempt_time = attempt_created_at or datetime.now(UTC)
    order_time = order_created_at or attempt_time
    async with db.session() as session:
        attempt = ManualCloseAttempt(
            task_id=task_pk,
            leg_id=leg_pk,
            attempt_no=1,
            idempotency_key=command.idempotency_key,
            signal_id=signal_id,
            round_id="a1",
            order_id=record["order_id"],
            status=status,
            requested_quantity=Decimal("2"),
            filled_quantity=ZERO,
            created_at=attempt_time,
        )
        session.add(attempt)
        await session.flush()
        attempt_pk = int(attempt.id)
    order = Order(
        order_id=record["order_id"],
        idempotency_key=command.idempotency_key,
        account_id=account_id,
        instance_id="manual",
        signal_id=signal_id,
        contract=TASK_CONTRACT,
        symbol="rb",
        direction=str(Direction.SHORT),
        offset=str(Offset.CLOSE),
        quantity=Decimal("2"),
        price_type="LIMIT",
        limit_price=Decimal("3000"),
        status=order_status,
        filled_quantity=filled,
        reject_reason=RESERVATION_REASON if order_status == "PENDING" else None,
        order_ref="1" if order_status != "PENDING" else None,
        created_at=order_time,
        updated_at=order_time,
    )
    async with db.session() as session:
        session.add(order)
        await session.flush()
    return attempt_pk, command.idempotency_key


async def _load_ownership(db: Database, pk: int) -> StrategyPositionOwnership:
    async with db.session() as session:
        return (
            await session.execute(
                select(StrategyPositionOwnership).where(
                    StrategyPositionOwnership.id == pk
                )
            )
        ).scalar_one()


async def _release_audits(db: Database) -> list[dict[str, Any]]:
    async with db.session() as session:
        rows = (
            await session.execute(
                select(AuditLog).where(
                    AuditLog.action == runner_module.AUDIT_OWNERSHIP_RELEASED
                )
            )
        ).scalars()
        return [dict(row.detail) for row in rows]


async def _seed_ownership(
    db: Database,
    account_id: int,
    *,
    symbol: str = "rb",
    contract: str = TASK_CONTRACT,
    instance_id: str = "si-ownership",
    remaining: str = "2",
    reserved: str = "0",
    direction: str = "LONG",
    rolling_plan_id: str | None = None,
) -> int:
    remaining_qty = Decimal(remaining)
    reserved_qty = Decimal(reserved)
    opened = max(remaining_qty, reserved_qty, Decimal("1"))
    async with db.session() as session:
        row = StrategyPositionOwnership(
            instance_id=instance_id,
            account_id=account_id,
            symbol=symbol,
            contract=contract,
            direction=direction,
            rule_id="r1",
            opened_qty=opened,
            remaining_qty=remaining_qty,
            reserved_qty=reserved_qty,
            rolling_plan_id=rolling_plan_id,
            acquired_at=datetime.now(UTC),
        )
        session.add(row)
        await session.flush()
        return int(row.id)


def _runner(
    sessions: dict[int, Any],
    clock: FakeClock,
    *,
    on_filled: Any = None,
) -> ManualCloseRunner:
    return ManualCloseRunner(
        sessions,
        tick_provider=lambda _contract, _account_id=None: None,
        lease_owner="test-runner",
        clock=clock,
        on_filled=on_filled,
    )


async def test_fill_completes_and_triggers_snapshot_callback(
    runner_db: Database,
) -> None:
    """对账未通过（B 口径）但实时持仓成功 → 只减仓成交并完成。"""
    db = runner_db
    account_id = await _seed_account(db)
    task_pk, _task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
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
    task_pk, _task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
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
    task_pk, _task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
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
    assert (
        await _count(db, RiskEvent, RiskEvent.rule == runner_module.RISK_TIMEOUT) == 1
    )


async def test_partial_fill_retries_remaining_with_new_attempt(
    runner_db: Database,
) -> None:
    """部分成交 + 执行器自身追价撤单 → 剩余量正常进入下一 attempt。"""
    db = runner_db
    account_id = await _seed_account(db)
    task_pk, _task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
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
    task_pk, _task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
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
    assert (
        await _count(db, RiskEvent, RiskEvent.rule == runner_module.RISK_SUPERSEDED)
        == 1
    )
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
    task_pk, _task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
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
    assert (
        await _count(db, RiskEvent, RiskEvent.rule == runner_module.RISK_SUPERSEDED)
        == 1
    )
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
    assert (
        await _count(db, AuditLog, AuditLog.action == "manual_close.task.recovered")
        == 1
    )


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
    task_pk, _task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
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
    assert (
        await _count(db, RiskEvent, RiskEvent.rule == runner_module.RISK_SUPERSEDED)
        == 1
    )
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
    task_pk, _task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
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
    sessions[account_id] = FakeSession(
        FakeExecutor(db, behavior="fill", gateway=gateway), gateway
    )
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
    task_pk, _task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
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
    task_pk, _task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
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
    assert (
        await _count(db, RiskEvent, RiskEvent.rule == runner_module.RISK_OVERLAP) == 1
    )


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
            update(ManualCloseTask)
            .where(ManualCloseTask.id == task_pk)
            .values(status=status, lease_owner=lease_owner)
        )
    executor = FakeExecutor(db, behavior="fill")
    clock = FakeClock()
    runner = _runner({account_id: FakeSession(executor, FakeGateway())}, clock)
    task, legs = await runner._load(task_pk)
    assert task.status == status

    await runner._submit_attempt(
        task, legs[0], Decimal("2"), tick=None, now=clock()
    )

    assert executor.calls == []
    assert await _count(db, ManualCloseAttempt) == 0
    assert await _count(db, Order) == 0
    stored = await _load_task(db, task_pk)
    assert stored.status == status
    assert stored.attempt_count == 0
    stored_legs = await _load_legs(db, task_pk)
    assert stored_legs[0].status == "PLANNED"
    assert stored_legs[0].current_attempt_no == 0


# ---------------------------------------------------------------- ownership 释放


async def test_completed_flat_releases_ownership_and_audits(
    runner_db: Database,
) -> None:
    """F-10 完成 + 柜台 flat + active ownership → 释放并写审计（同任务事务）。"""
    db = runner_db
    account_id = await _seed_account(db)
    ownership_pk = await _seed_ownership(db, account_id, remaining="2")
    task_pk, task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)
    clock = FakeClock()

    assert (
        await _runner({account_id: FakeSession(executor, gateway)}, clock).run_once()
        == 1
    )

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
    task_pk, _task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "1")]
    )
    gateway = FakeGateway()  # 初始柜台 2 手，本次只平 1 手
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)
    clock = FakeClock()

    assert (
        await _runner({account_id: FakeSession(executor, gateway)}, clock).run_once()
        == 1
    )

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
    task_pk, _task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)
    clock = FakeClock()

    assert (
        await _runner({account_id: FakeSession(executor, gateway)}, clock).run_once()
        == 1
    )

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
    task_pk, _task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)
    clock = FakeClock()

    assert (
        await _runner({account_id: FakeSession(executor, gateway)}, clock).run_once()
        == 1
    )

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
    task_pk, _task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)
    clock = FakeClock()

    assert (
        await _runner({account_id: FakeSession(executor, gateway)}, clock).run_once()
        == 1
    )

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
    task_pk, _task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)
    clock = FakeClock()

    assert (
        await _runner({account_id: FakeSession(executor, gateway)}, clock).run_once()
        == 1
    )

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
    task_pk, _task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)
    clock = FakeClock()

    assert (
        await _runner({account_id: FakeSession(executor, gateway)}, clock).run_once()
        == 1
    )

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
    task_pk, task_id, _legs = await _make_task(
        db, account_a, legs=[("CLOSE_YESTERDAY", "2")]
    )
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)
    clock = FakeClock()

    assert (
        await _runner({account_a: FakeSession(executor, gateway)}, clock).run_once()
        == 1
    )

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
    task_pk, _task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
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


# ---------------------------------------------------------------- F-10 P1 保护单自动撤销


async def _seed_owner(db: Database) -> int:
    """保护单/换月计划需要非空 owner_id（web_users FK）。"""
    async with db.session() as session:
        user = WebUser(
            username=f"mc-owner-{uuid4().hex[:8]}",
            password_hash="x",
            role="user",
        )
        session.add(user)
        await session.flush()
        return int(user.id)


def _symbol_of(contract: str) -> str:
    return "".join(ch for ch in contract if not ch.isdigit())


async def _seed_protective(
    db: Database,
    account_id: int,
    owner_id: int,
    *,
    contract: str = TASK_CONTRACT,
    position_direction: str = "LONG",
    status: str = "ARMED",
    oco_group: str | None = None,
    roll_plan_id: str | None = None,
    instance_id: str | None = None,
    kind: str = "STOP_LOSS",
    quantity: str = "2",
) -> str:
    async with db.session() as session:
        # 默认早于数量收敛新单宽限，避免快照回调把刚种下的保护单当成新单跳过。
        old = datetime.now(UTC) - timedelta(
            seconds=po_service.PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS + 60
        )
        row = ProtectiveOrder(
            protective_id=f"po-{uuid4().hex[:10]}",
            owner_id=owner_id,
            account_id=account_id,
            instance_id=instance_id,
            contract=contract,
            symbol=_symbol_of(contract),
            position_direction=position_direction,
            kind=kind,
            trigger_price=Decimal("2900"),
            trigger_when="LTE",
            quantity=Decimal(quantity),
            oco_group=oco_group,
            status=status,
            roll_plan_id=roll_plan_id,
            created_by="manual",
            created_at=old,
            updated_at=old,
        )
        session.add(row)
        await session.flush()
        return str(row.protective_id)


async def _load_protective(db: Database, protective_id: str) -> ProtectiveOrder:
    async with db.session() as session:
        return (
            await session.execute(
                select(ProtectiveOrder).where(
                    ProtectiveOrder.protective_id == protective_id
                )
            )
        ).scalar_one()


async def _auto_cancel_audits(db: Database) -> list[dict[str, Any]]:
    async with db.session() as session:
        rows = (
            await session.execute(
                select(AuditLog)
                .where(AuditLog.action == runner_module.AUDIT_PROTECTIVE_AUTO_CANCEL)
                .order_by(AuditLog.id)
            )
        ).scalars()
        return [dict(row.detail) for row in rows]


async def _completed_audit_detail(db: Database, task_id: str) -> dict[str, Any]:
    async with db.session() as session:
        rows = (
            await session.execute(
                select(AuditLog).where(
                    AuditLog.action == "manual_close.task.completed"
                )
            )
        ).scalars()
        for row in rows:
            if row.detail.get("task_id") == task_id:
                return dict(row.detail)
    raise AssertionError(f"未找到任务完成审计 task_id={task_id}")


async def _seed_roll_plan(
    db: Database,
    account_id: int,
    owner_id: int,
    *,
    old_contract: str = TASK_CONTRACT,
    new_contract: str = "rb2705",
    direction: str = "LONG",
    status: str = "WAITING_EXEC_BAR",
) -> str:
    plan_id = f"rp-{uuid4().hex[:10]}"
    async with db.session() as session:
        session.add(
            RollPlan(
                plan_id=plan_id,
                owner_id=owner_id,
                account_id=account_id,
                symbol=_symbol_of(old_contract),
                old_contract=old_contract,
                new_contract=new_contract,
                direction=direction,
                trigger_source="manual",
                status=status,
                ownership_kind="MANUAL",
                planned_qty=Decimal("0"),
            )
        )
        await session.flush()
    return plan_id


async def _seed_open_order(
    db: Database,
    account_id: int,
    *,
    contract: str = TASK_CONTRACT,
    direction: str = "LONG",
    status: str = "SUBMITTED",
) -> str:
    order_id = f"mc-open-{uuid4().hex[:10]}"
    async with db.session() as session:
        session.add(
            Order(
                order_id=order_id,
                idempotency_key=f"idem-{uuid4().hex}",
                account_id=account_id,
                instance_id="manual",
                contract=contract,
                symbol=_symbol_of(contract),
                direction=direction,
                offset=Offset.OPEN.value,
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal("3000"),
                status=status,
                filled_quantity=ZERO,
            )
        )
        await session.flush()
    return order_id


async def test_completed_flat_cancels_same_scope_armed_protectives_with_oco_sibling(
    runner_db: Database,
) -> None:
    """同四元组 ARMED（含 OCO 兄弟）同撤，不调交易所撤单。"""
    db = runner_db
    account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    main_id = await _seed_protective(db, account_id, owner_id, oco_group="oco-a")
    sibling_id = await _seed_protective(db, account_id, owner_id, oco_group="oco-a")
    task_pk, task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)

    assert (
        await _runner({account_id: FakeSession(executor, gateway)}, FakeClock()).run_once()
        == 1
    )

    assert (await _load_task(db, task_pk)).status == "COMPLETED"
    assert (await _load_protective(db, main_id)).status == "CANCELLED"
    assert (await _load_protective(db, sibling_id)).status == "CANCELLED"
    audits = await _auto_cancel_audits(db)
    assert {item["protective_id"] for item in audits} == {main_id, sibling_id}
    assert executor.cancel_calls == []
    detail = await _completed_audit_detail(db, task_id)
    assert detail["protective_auto_cancel_count"] == 2
    assert set(detail["protective_auto_cancel_ids"]) == {main_id, sibling_id}
    assert detail["protective_auto_cancel_skipped"] == []
    assert detail["auto_cancel_orders"] is False


async def test_completed_flat_leaves_triggered_protective_untouched(
    runner_db: Database,
) -> None:
    """TRIGGERED 保护单不参与撤销（在途减仓由网关自行收敛）。"""
    db = runner_db
    account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    triggered_id = await _seed_protective(db, account_id, owner_id, status="TRIGGERED")
    task_pk, _task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
    task = await _load_task(db, task_pk)
    legs = await _load_legs(db, task_pk)
    runner = _runner({}, FakeClock())

    await runner._finish(
        task,
        legs,
        "COMPLETED",
        code="COMPLETED",
        error=None,
        now=datetime.now(UTC),
        position=RealtimePosition(total=ZERO, today=ZERO, yesterday=ZERO),
    )

    assert (await _load_task(db, task_pk)).status == "COMPLETED"
    assert (await _load_protective(db, triggered_id)).status == "TRIGGERED"
    assert await _auto_cancel_audits(db) == []


async def test_completed_flat_does_not_touch_other_scope_protective_orders(
    runner_db: Database,
) -> None:
    """异账号 / 异合约 / 异方向的 ARMED 保护单一律不动。"""
    db = runner_db
    account_id = await _seed_account(db)
    other_account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    other_contract = await _seed_protective(
        db, account_id, owner_id, contract="rb2705"
    )
    other_account = await _seed_protective(db, other_account_id, owner_id)
    other_direction = await _seed_protective(
        db, account_id, owner_id, position_direction="SHORT"
    )
    task_pk, task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)

    assert (
        await _runner({account_id: FakeSession(executor, gateway)}, FakeClock()).run_once()
        == 1
    )

    assert (await _load_task(db, task_pk)).status == "COMPLETED"
    for protective_id in (other_contract, other_account, other_direction):
        assert (await _load_protective(db, protective_id)).status == "ARMED"
    assert await _auto_cancel_audits(db) == []
    detail = await _completed_audit_detail(db, task_id)
    assert detail["protective_auto_cancel_count"] == 0
    assert detail["protective_auto_cancel_ids"] == []
    assert detail["auto_cancel_orders"] is False


async def test_completed_flat_without_armed_writes_no_auto_cancel_audit(
    runner_db: Database,
) -> None:
    """无 ARMED 单：任务照常 COMPLETED，0 条逐单审计（Q7 不写 noop）。"""
    db = runner_db
    account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    cancelled_id = await _seed_protective(db, account_id, owner_id, status="CANCELLED")
    task_pk, task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)

    assert (
        await _runner({account_id: FakeSession(executor, gateway)}, FakeClock()).run_once()
        == 1
    )

    assert (await _load_task(db, task_pk)).status == "COMPLETED"
    assert (await _load_protective(db, cancelled_id)).status == "CANCELLED"
    assert await _auto_cancel_audits(db) == []
    detail = await _completed_audit_detail(db, task_id)
    assert detail["protective_auto_cancel_count"] == 0
    assert detail["protective_auto_cancel_ids"] == []


async def test_repeated_completion_does_not_cancel_protectives_again(
    runner_db: Database,
) -> None:
    """重复完成（任务已 COMPLETED）不产生第二次撤销。"""
    db = runner_db
    account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    protective_id = await _seed_protective(db, account_id, owner_id)
    task_pk, _task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)
    clock = FakeClock()
    runner = _runner({account_id: FakeSession(executor, gateway)}, clock)

    assert await runner.run_once() == 1
    assert len(await _auto_cancel_audits(db)) == 1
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

    assert (await _load_protective(db, protective_id)).status == "CANCELLED"
    assert len(await _auto_cancel_audits(db)) == 1


async def test_auto_cancel_audit_detail_contains_scope_and_task_fields(
    runner_db: Database,
) -> None:
    """逐单审计含 reason/manual_close_task_id/oco_group/roll_plan_id/instance_id。"""
    db = runner_db
    account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    protective_id = await _seed_protective(
        db,
        account_id,
        owner_id,
        oco_group="oco-detail",
        instance_id="si-protect",
        kind="TAKE_PROFIT",
        quantity="2",
    )
    task_pk, task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)

    assert (
        await _runner({account_id: FakeSession(executor, gateway)}, FakeClock()).run_once()
        == 1
    )

    assert (await _load_task(db, task_pk)).status == "COMPLETED"
    assert await _auto_cancel_audits(db) == [
        {
            "protective_id": protective_id,
            "account_id": account_id,
            "symbol": "rb",
            "contract": TASK_CONTRACT,
            "position_direction": "LONG",
            "before_status": "ARMED",
            "after_status": "CANCELLED",
            "reason": "MANUAL_CLOSE_FLAT",
            "manual_close_task_id": task_id,
            "oco_group": "oco-detail",
            "roll_plan_id": None,
            "instance_id": "si-protect",
            "kind": "TAKE_PROFIT",
            "quantity": "2",
        }
    ]


async def test_completed_flat_skips_scope_with_active_roll_plan(
    runner_db: Database,
) -> None:
    """scope 存在非终态 RollPlan → 整体跳过，保护单保持 ARMED 且留痕。"""
    db = runner_db
    account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    plan_id = await _seed_roll_plan(db, account_id, owner_id, status="PROTECTIVE_REBUILDING")
    protective_id = await _seed_protective(db, account_id, owner_id)
    task_pk, task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)

    assert (
        await _runner({account_id: FakeSession(executor, gateway)}, FakeClock()).run_once()
        == 1
    )

    assert (await _load_task(db, task_pk)).status == "COMPLETED"
    assert (await _load_protective(db, protective_id)).status == "ARMED"
    assert await _auto_cancel_audits(db) == []
    detail = await _completed_audit_detail(db, task_id)
    assert detail["protective_auto_cancel_count"] == 0
    assert detail["protective_auto_cancel_skipped"] == [
        {"reason": "ROLL_IN_PROGRESS", "roll_plan_id": plan_id}
    ]


async def test_completed_flat_skips_roll_linked_row_when_plan_terminal(
    runner_db: Database,
) -> None:
    """计划已终态时：roll_plan_id 非空的行跳过（ROLL_ROW），其它 ARMED 照撤。"""
    db = runner_db
    account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    plan_id = await _seed_roll_plan(db, account_id, owner_id, status="COMPLETED")
    linked_id = await _seed_protective(db, account_id, owner_id, roll_plan_id=plan_id)
    plain_id = await _seed_protective(db, account_id, owner_id)
    task_pk, task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)

    assert (
        await _runner({account_id: FakeSession(executor, gateway)}, FakeClock()).run_once()
        == 1
    )

    assert (await _load_task(db, task_pk)).status == "COMPLETED"
    assert (await _load_protective(db, linked_id)).status == "ARMED"
    assert (await _load_protective(db, plain_id)).status == "CANCELLED"
    assert [item["protective_id"] for item in await _auto_cancel_audits(db)] == [
        plain_id
    ]
    detail = await _completed_audit_detail(db, task_id)
    assert detail["protective_auto_cancel_skipped"] == [
        {"protective_id": linked_id, "reason": "ROLL_ROW"}
    ]


async def test_completed_flat_records_pending_open_orders_without_auto_cancel(
    runner_db: Database,
) -> None:
    """Q2：同 scope 未成交 OPEN 挂单只留痕 + P1 风险事件，不撤不改状态。"""
    db = runner_db
    account_id = await _seed_account(db)
    open_order_id = await _seed_open_order(db, account_id, status="SUBMITTED")
    task_pk, task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)

    assert (
        await _runner({account_id: FakeSession(executor, gateway)}, FakeClock()).run_once()
        == 1
    )

    assert (await _load_task(db, task_pk)).status == "COMPLETED"
    detail = await _completed_audit_detail(db, task_id)
    assert detail["pending_open_orders"] == [open_order_id]
    assert executor.cancel_calls == []
    async with db.session() as session:
        stored = (
            await session.execute(select(Order).where(Order.order_id == open_order_id))
        ).scalar_one()
    assert stored.status == "SUBMITTED"
    assert (
        await _count(db, RiskEvent, RiskEvent.rule == runner_module.RISK_PENDING_OPEN)
        == 1
    )


async def test_auto_cancel_failure_rolls_back_completion_and_keeps_task_active(
    runner_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """撤销 SQL 抛错 → 同事务回滚：任务非终态、保护单仍 ARMED、ownership 未释放。"""
    db = runner_db
    account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    protective_id = await _seed_protective(db, account_id, owner_id)
    ownership_pk = await _seed_ownership(db, account_id, remaining="2")
    task_pk, _task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )

    async def _raise(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("自动撤销保护单失败")

    monkeypatch.setattr(ManualCloseRunner, "_cancel_protectives_in_session", _raise)
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)

    assert (
        await _runner({account_id: FakeSession(executor, gateway)}, FakeClock()).run_once()
        == 1
    )

    task = await _load_task(db, task_pk)
    # 异常上抛语义不变（run_once 记日志后仍走原 defer）：活动态而非终态。
    assert task.status == "RETRY_WAIT"
    assert task.status != "COMPLETED"
    assert task.completed_at is None
    assert (await _load_protective(db, protective_id)).status == "ARMED"
    ownership = await _load_ownership(db, ownership_pk)
    assert ownership.remaining_qty == Decimal("2")
    assert ownership.released_at is None
    assert await _release_audits(db) == []
    assert await _auto_cancel_audits(db) == []
    assert (
        await _count(db, AuditLog, AuditLog.action == "manual_close.task.completed")
        == 0
    )


async def test_deadline_escalates_manual_required_when_completion_keeps_failing(
    runner_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """撤销持续抛错 + next_retry 被截断到 deadline → 到点仍转 MANUAL_REQUIRED。"""
    db = runner_db
    account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    protective_id = await _seed_protective(db, account_id, owner_id)
    task_pk, _task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )

    async def _raise(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("自动撤销保护单失败")

    monkeypatch.setattr(ManualCloseRunner, "_cancel_protectives_in_session", _raise)
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)
    clock = FakeClock()
    runner = _runner({account_id: FakeSession(executor, gateway)}, clock)

    # 第 1 轮：成交后完成被撤销 SQL 打断 → 原 defer（WAIT）。
    assert await runner.run_once() == 1
    assert (await _load_task(db, task_pk)).status == "RETRY_WAIT"

    # 第 2 轮：临近 deadline 再次抛错 → next_retry 被截断到 deadline（依据）。
    clock.advance(timedelta(minutes=29, seconds=59))
    assert await runner.run_once() == 1
    task = await _load_task(db, task_pk)
    assert task.status == "RETRY_WAIT"
    assert task.next_retry_at == task.deadline_at

    # 第 3 轮：仅过 2 秒（远小于任何退避）即被重领 → 必须转人工而非热重试。
    clock.advance(timedelta(seconds=2))
    assert await runner.run_once() == 1
    task = await _load_task(db, task_pk)
    assert task.status == "MANUAL_REQUIRED"
    assert task.last_error_code == "DEADLINE_EXCEEDED"
    assert (await _load_protective(db, protective_id)).status == "ARMED"
    assert await _auto_cancel_audits(db) == []
    assert (
        await _count(db, RiskEvent, RiskEvent.rule == runner_module.RISK_TIMEOUT) == 1
    )


async def test_auto_cancel_ignores_roll_plan_with_opposite_direction(
    runner_db: Database,
) -> None:
    """同合约反向（SHORT）非终态 RollPlan 不属于本 scope → 照常撤销。"""
    db = runner_db
    account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    await _seed_roll_plan(
        db, account_id, owner_id, direction="SHORT", status="PROTECTIVE_REBUILDING"
    )
    protective_id = await _seed_protective(db, account_id, owner_id)
    task_pk, task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)

    assert (
        await _runner({account_id: FakeSession(executor, gateway)}, FakeClock()).run_once()
        == 1
    )

    assert (await _load_task(db, task_pk)).status == "COMPLETED"
    assert (await _load_protective(db, protective_id)).status == "CANCELLED"
    assert [item["protective_id"] for item in await _auto_cancel_audits(db)] == [
        protective_id
    ]
    detail = await _completed_audit_detail(db, task_id)
    assert detail["protective_auto_cancel_count"] == 1
    assert detail["protective_auto_cancel_skipped"] == []


async def test_completion_uses_shared_flat_sweep_helper_with_task_scope(
    runner_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """人工完成走共享 helper，并限定 task scope（不撤其它合约/方向）。"""
    db = runner_db
    account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    task_scope_id = await _seed_protective(db, account_id, owner_id)
    other_contract_id = await _seed_protective(
        db, account_id, owner_id, contract="rb2705"
    )
    other_direction_id = await _seed_protective(
        db, account_id, owner_id, position_direction="SHORT"
    )
    task_pk, task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "2")]
    )
    calls: list[dict[str, Any]] = []
    original = runner_module.cancel_flat_armed_protectives

    async def spy(*args: Any, **kwargs: Any) -> Any:
        calls.append(dict(kwargs))
        return await original(*args, **kwargs)

    monkeypatch.setattr(runner_module, "cancel_flat_armed_protectives", spy)
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)

    assert (
        await _runner({account_id: FakeSession(executor, gateway)}, FakeClock()).run_once()
        == 1
    )

    assert (await _load_task(db, task_pk)).status == "COMPLETED"
    assert len(calls) == 1
    assert set(calls[0]["target_scopes"]) == {(TASK_CONTRACT, "LONG")}
    assert calls[0]["active_scopes"] == ()
    assert calls[0]["reason"] == runner_module.AUTO_CANCEL_REASON_FLAT
    assert calls[0]["min_age_seconds"] == 0.0
    assert calls[0]["skip_all_roll_rows"] is True
    assert calls[0]["write_audit"] is False
    assert calls[0]["source"] is None
    assert calls[0]["audit_extra"] == {"manual_close_task_id": task_id}

    assert (await _load_protective(db, task_scope_id)).status == "CANCELLED"
    assert (await _load_protective(db, other_contract_id)).status == "ARMED"
    assert (await _load_protective(db, other_direction_id)).status == "ARMED"
    audits = await _auto_cancel_audits(db)
    assert [item["protective_id"] for item in audits] == [task_scope_id]
    assert audits[0]["manual_close_task_id"] == task_id
    detail = await _completed_audit_detail(db, task_id)
    assert detail["protective_auto_cancel_count"] == 1
    assert detail["protective_auto_cancel_ids"] == [task_scope_id]
    assert detail["protective_auto_cancel_skipped"] == []


async def test_partial_close_then_snapshot_callback_shrinks_protective(
    runner_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """人工部分平仓 remaining>0：任务完成不撤保护单，快照回调按剩余持仓缩量。"""
    from futures_trading.processes import trade_gateway as tg_module
    from futures_trading.processes.trade_gateway import TradeGateway
    from futures_trading.trading.application.risk_protection import (
        order_service as po_service,
    )

    db = runner_db
    account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    protective_id = await _seed_protective(
        db, account_id, owner_id, quantity="2"
    )
    task_pk, _task_id, _legs = await _make_task(
        db, account_id, legs=[("CLOSE_YESTERDAY", "1")]
    )
    gateway_broker = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway_broker)
    runner_session = FakeSession(executor, gateway_broker)
    monkeypatch.setattr(tg_module, "database", db)

    async def _noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", _noop)
    trade_gateway = TradeGateway([], dry_run=True)
    callback_accounts: list[int] = []

    async def _on_filled(account: int) -> None:
        callback_accounts.append(account)
        await trade_gateway._refresh_position_snapshot(  # noqa: SLF001
            account, {account: runner_session}
        )

    try:
        assert (
            await _runner(
                {account_id: runner_session}, FakeClock(), on_filled=_on_filled
            ).run_once()
            == 1
        )
    finally:
        trade_gateway._quote_redis.close()

    task = await _load_task(db, task_pk)
    assert task.status == "COMPLETED"
    assert task.result_remaining is not None
    assert Decimal(task.result_remaining) == Decimal("1")
    assert callback_accounts == [account_id]
    row = await _load_protective(db, protective_id)
    assert row.status == "ARMED"
    assert Decimal(row.quantity) == Decimal("1")
    async with db.session() as session:
        audits = (
            await session.execute(
                select(AuditLog)
                .where(
                    AuditLog.action
                    == po_service.AUDIT_PROTECTIVE_QUANTITY_SYNC
                )
                .order_by(AuditLog.id)
            )
        ).scalars()
        details = [dict(item.detail) for item in audits]
    assert [item["protective_id"] for item in details] == [protective_id]
    assert details[0]["before_quantity"] == "2"
    assert details[0]["after_quantity"] == "1"
