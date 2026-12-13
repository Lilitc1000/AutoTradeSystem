"""人工平仓测试共享 fake 网关/执行器、种子与状态读取助手。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from futures_trading.common.market_data_dto import Tick
from futures_trading.common.order_contract import Direction, Offset, PriceType
from futures_trading.common.order_dto import OrderCommand
from futures_trading.common.types import ZERO, Price, Quantity
from futures_trading.trading.application.execution import manual_close_runner as runner_module
from futures_trading.trading.application.execution import order_projection as order_projection_module
from futures_trading.trading.application.execution.manual_close_runner import (
    ManualCloseRunner,
)
from futures_trading.trading.application.execution.order_projection import (
    RESERVATION_REASON,
    command_reservation_record,
    persist_order_record,
)
from futures_trading.trading.application.risk_protection import order_service as po_service
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    ManualCloseAttempt,
    ManualCloseLeg,
    ManualCloseTask,
    Order,
    ProtectiveOrder,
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
        row["TodayPosition"] = str(max(Decimal(str(row.get("TodayPosition", "0"))) - filled, ZERO))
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
                        action=("order.cancel.request" if cancel_audit == "system" else "order.cancel.executor"),
                        actor=("manual-user" if cancel_audit == "system" else "trade_gateway"),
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
        return (await session.execute(select(ManualCloseTask).where(ManualCloseTask.id == task_pk))).scalar_one()


async def _load_legs(db: Database, task_pk: int) -> list[ManualCloseLeg]:
    async with db.session() as session:
        return list(
            (
                await session.execute(
                    select(ManualCloseLeg).where(ManualCloseLeg.task_id == task_pk).order_by(ManualCloseLeg.leg_no)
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
            await session.execute(select(StrategyPositionOwnership).where(StrategyPositionOwnership.id == pk))
        ).scalar_one()


async def _release_audits(db: Database) -> list[dict[str, Any]]:
    async with db.session() as session:
        rows = (
            await session.execute(select(AuditLog).where(AuditLog.action == runner_module.AUDIT_OWNERSHIP_RELEASED))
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
        old = datetime.now(UTC) - timedelta(seconds=po_service.PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS + 60)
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
            await session.execute(select(ProtectiveOrder).where(ProtectiveOrder.protective_id == protective_id))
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
            await session.execute(select(AuditLog).where(AuditLog.action == "manual_close.task.completed"))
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
