"""换月执行器（RC-G2）：状态机、先平后开、部分成交、超量、retained、重启恢复。

真实 PG（db fixture）；下单全部走 fake submit，不触真实账号/CTP。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, update

from futures_trading.common.beijing_time import CST
from futures_trading.common.types import Quantity
from futures_trading.trading.application import protective_order_service
from futures_trading.trading.application import roll_executor as executor
from futures_trading.trading.application.dtos import OrderCommand, PriceType
from futures_trading.trading.application.roll_executor import (
    RISK_EXEC_BAR_MISSED,
    RISK_OVERFILL,
    RISK_RETAINED,
    RollExecutor,
    order_signal_id,
)
from futures_trading.trading.domain.model.order import Offset
from futures_trading.trading.domain.model.signal import Direction
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    Order,
    RiskEvent,
    RollLeg,
    RollPlan,
)
from tests.support import roll as support

pytestmark = pytest.mark.asyncio

PLAN = "roll-abc123def456"


async def test_local_time_helpers_use_cst_without_plus_eight() -> None:
    """naive 按 CST 贴时区不 +8；aware UTC 换到 CST 墙钟（16:00 跨自然日）。"""
    naive = datetime(2026, 11, 3, 21, 0)
    assert executor._as_local(naive) == datetime(2026, 11, 3, 21, 0, tzinfo=CST)
    assert executor._naive_local(datetime(2026, 11, 3, 15, 59, 59, tzinfo=UTC)) == datetime(
        2026, 11, 3, 23, 59, 59
    )
    assert executor._naive_local(datetime(2026, 11, 3, 16, 0, tzinfo=UTC)) == datetime(
        2026, 11, 4, 0, 0
    )


@pytest.fixture
async def roll_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(executor, "database", db)
    monkeypatch.setattr(protective_order_service, "database", db)
    return db


async def _seed(
    db: Database,
    *,
    strategy_qty: str = "5",
    manual_qty: str = "0",
    close_legs: list[str] | None = None,
    open_qty: str | None = None,
    target: datetime | None = None,
) -> tuple[int, str]:
    owner_id, account_id = await support.seed_account(db, username=f"roll-{PLAN}")
    await support.seed_ownership(db, account_id=account_id, symbol="rb", contract="rb2701")
    await support.seed_plan(
        db,
        plan_id=PLAN,
        owner_id=owner_id,
        account_id=account_id,
        strategy_qty=strategy_qty,
        manual_qty=manual_qty,
        close_legs=close_legs or [str(Decimal(strategy_qty) + Decimal(manual_qty))],
        open_qty=open_qty,
        target=target,
    )
    return account_id, PLAN


async def _risks(db: Database, rule: str) -> list[RiskEvent]:
    async with db.session() as session:
        return list(
            (
                await session.execute(
                    select(RiskEvent).where(RiskEvent.rule == rule)
                )
            ).scalars()
        )


async def _audits(db: Database, action: str) -> list[AuditLog]:
    async with db.session() as session:
        return list(
            (
                await session.execute(
                    select(AuditLog).where(AuditLog.action == action)
                )
            ).scalars()
        )


class TestHappyPath:
    async def test_close_then_open_then_complete(self, roll_db: Database) -> None:
        account_id, plan_id = await _seed(
            roll_db, close_legs=["2", "3"], strategy_qty="5"
        )
        submit = support.FakeSubmit()
        deps = support.make_deps(account_id=account_id, submit=submit)

        report = await RollExecutor(deps).run_once()

        plan = await support.reload_plan(roll_db, plan_id)
        assert plan.status == "COMPLETED"
        assert plan.close_filled == Decimal("5")
        assert plan.open_filled == Decimal("5")
        assert plan.finished_at is not None
        assert report.completed == [plan_id]

        # 顺序：先平今、再平昨、最后开新；开新时旧腿已全部成交。
        offsets = [command.offset for command in submit.commands]
        assert offsets == [
            Offset.CLOSE_TODAY,
            Offset.CLOSE_YESTERDAY,
            Offset.OPEN,
        ]
        assert submit.commands[0].quantity == Decimal("2")
        assert submit.commands[1].quantity == Decimal("3")
        assert submit.commands[2].direction is Direction.LONG
        assert submit.commands[0].direction is Direction.SHORT
        assert all(
            command.account_id == account_id for command in submit.commands
        )
        assert all(
            len(command.signal_id or "") <= 32 for command in submit.commands
        )
        assert all(
            (command.signal_id or "").startswith(plan_id)
            for command in submit.commands
        )

        ownership = await support.load_ownership(roll_db, account_id, "rb")
        assert ownership is not None
        assert ownership.contract == "rb2705"
        assert ownership.remaining_qty == Decimal("5")
        assert ownership.rolling_plan_id is None

        assert len(await _audits(roll_db, "roll.close_submitted")) == 1
        assert len(await _audits(roll_db, "roll.open_submitted")) == 1
        assert len(await _audits(roll_db, "roll.close_filled")) == 1
        assert len(await _audits(roll_db, "roll.open_filled")) == 1
        assert len(await _audits(roll_db, "roll.completed")) == 1

    async def test_signal_id_is_stable_and_short(self, roll_db: Database) -> None:
        account_id, plan_id = await _seed(roll_db)
        legs = await support.load_legs(roll_db, plan_id)
        close_leg = next(leg for leg in legs if leg.leg_type == "CLOSE_OLD")
        open_leg = next(leg for leg in legs if leg.leg_type == "OPEN_NEW")
        close_signal = order_signal_id(plan_id, close_leg, Offset.CLOSE_TODAY)
        open_signal = order_signal_id(plan_id, open_leg, Offset.OPEN)
        assert close_signal.startswith(plan_id)
        assert len(close_signal) <= 32 and len(open_signal) <= 32
        # 同组 close/open 不得共用幂等键；平今/平昨也必须不同。
        assert close_signal != open_signal
        assert order_signal_id(plan_id, close_leg, Offset.CLOSE_TODAY) != order_signal_id(
            plan_id, close_leg, Offset.CLOSE_YESTERDAY
        )

    async def test_partial_close_resubmits_remaining(self, roll_db: Database) -> None:
        account_id, _ = await _seed(
            roll_db,
            close_legs=["5"],
            target=support.NOW - timedelta(minutes=1),
        )
        deps = support.make_deps(
            account_id=account_id,
            submit=support.FakeSubmit(results=[support.fill("5", "2")]),
            snapshot=support.build_snapshot(today="5", yesterday="0"),
        )

        executor_instance = RollExecutor(deps)
        await executor_instance.run_once()
        await executor_instance.run_once()

        # 第一轮部分成交 2，下一轮按剩余 3 重报（ExecutionService 内部撤余
        # 重报由它自身负责；计划层只保证下一次提交量 = 剩余）。
        commands = deps.submit.commands  # type: ignore[attr-defined]
        assert [c.quantity for c in commands[:2]] == [Decimal("5"), Decimal("3")]
        assert (await support.reload_plan(roll_db, PLAN)).status == "COMPLETED"


class TestNeverOpenBeforeClose:
    async def test_partial_close_does_not_submit_open(
        self, roll_db: Database
    ) -> None:
        account_id, _ = await _seed(roll_db, close_legs=["2", "3"])
        submit = support.FakeSubmit(
            results=[support.fill("2", "2")], zero_close=True
        )
        deps = support.make_deps(account_id=account_id, submit=submit)

        for _ in range(3):
            await RollExecutor(deps).run_once()

        assert submit.commands
        assert all(
            c.offset in (Offset.CLOSE_TODAY, Offset.CLOSE_YESTERDAY)
            for c in submit.commands
        )
        plan = await support.reload_plan(roll_db, PLAN)
        assert plan.status == "MANUAL_REQUIRED"
        assert plan.close_filled == Decimal("2")
        assert not any(c.offset is Offset.OPEN for c in submit.commands)
        assert await _risks(roll_db, "ROLL_PARTIAL_STUCK")

    async def test_submit_error_counts_as_retry(
        self, roll_db: Database
    ) -> None:
        account_id, _ = await _seed(roll_db, close_legs=["5"])
        submit = support.FakeSubmit(
            results=[RuntimeError("account not reconciled")] * 3
        )
        deps = support.make_deps(account_id=account_id, submit=submit)

        for _ in range(3):
            await RollExecutor(deps).run_once()

        plan = await support.reload_plan(roll_db, PLAN)
        assert plan.status == "MANUAL_REQUIRED"
        assert not any(c.offset is Offset.OPEN for c in submit.commands)


class TestOverfill:
    async def test_close_overfill_is_p0_manual(self, roll_db: Database) -> None:
        account_id, _ = await _seed(roll_db, close_legs=["5"])
        submit = support.FakeSubmit(results=[support.fill("5", "6")])
        deps = support.make_deps(account_id=account_id, submit=submit)

        await RollExecutor(deps).run_once()

        plan = await support.reload_plan(roll_db, PLAN)
        assert plan.status == "MANUAL_REQUIRED"
        risks = await _risks(roll_db, RISK_OVERFILL)
        assert risks and risks[0].severity == "P0"


class TestMixedOwnershipFallback:
    async def test_partial_strategy_close_does_not_inflate_ownership(
        self, roll_db: Database
    ) -> None:
        account_id, plan_id = await _seed(roll_db, strategy_qty="5", close_legs=["5"])
        # 混仓：同一计划补 MANUAL 组 3 手（手工/外部仓不参与 ownership）。
        async with roll_db.session() as session:
            plan = (
                await session.execute(select(RollPlan).where(RollPlan.plan_id == plan_id))
            ).scalar_one()
            plan.planned_qty = Decimal("8")
            plan.manual_qty = Decimal("3")
            plan.ownership_kind = "MIXED"
            session.add_all(
                [
                    RollLeg(
                        plan_id=int(plan.id),
                        leg_group="MANUAL",
                        leg_type="CLOSE_OLD",
                        seq=0,
                        contract="rb2701",
                        direction="LONG",
                        quantity=Decimal("3"),
                        filled_qty=Decimal("0"),
                        status="PENDING",
                    ),
                    RollLeg(
                        plan_id=int(plan.id),
                        leg_group="MANUAL",
                        leg_type="OPEN_NEW",
                        seq=0,
                        contract="rb2705",
                        direction="LONG",
                        quantity=Decimal("3"),
                        filled_qty=Decimal("0"),
                        status="PENDING",
                    ),
                ]
            )
        # 策略平旧今仓成交 2 手，其余全部零成交 → 三轮后转人工。
        submit = support.FakeSubmit(results=[support.fill("2", "2")], zero_close=True)
        deps = support.make_deps(
            account_id=account_id,
            submit=submit,
            snapshot=support.build_snapshot(quantity="8", today="5", yesterday="3"),
        )

        for _ in range(4):
            await RollExecutor(deps).run_once()

        plan_after = await support.reload_plan(roll_db, plan_id)
        assert plan_after.status == "MANUAL_REQUIRED"
        ownership = await support.load_ownership(roll_db, account_id, "rb")
        assert ownership is not None
        # 只扣 STRATEGY 已平 2 手；不得用 total planned(8) 或全组 close_filled。
        assert Decimal(ownership.remaining_qty) == Decimal("3")
        assert Decimal(ownership.closed_for_roll_qty) == Decimal("0")
        assert ownership.contract == "rb2701"
        assert ownership.rolling_plan_id is None


class TestMultiRoundReconcile:
    async def test_reconcile_aggregates_all_rounds_of_leg(
        self, roll_db: Database
    ) -> None:
        account_id, plan_id = await _seed(roll_db, close_legs=["5"])
        legs = await support.load_legs(roll_db, plan_id)
        leg = legs[0]
        signal = order_signal_id(plan_id, leg, Offset.CLOSE_TODAY)
        async with roll_db.session() as session:
            session.add_all(
                [
                    Order(
                        order_id="strat-rb-1-r1",
                        idempotency_key="key-r1",
                        account_id=account_id,
                        instance_id="strat-rb-1",
                        signal_id=signal,
                        contract="rb2701",
                        symbol="rb",
                        direction="SHORT",
                        offset="CLOSE_TODAY",
                        quantity=Decimal("5"),
                        price_type="MARKET",
                        status="FILLED",
                        filled_quantity=Decimal("2"),
                    ),
                    Order(
                        order_id="strat-rb-1-r2",
                        idempotency_key="key-r2",
                        account_id=account_id,
                        instance_id="strat-rb-1",
                        signal_id=signal,
                        contract="rb2701",
                        symbol="rb",
                        direction="SHORT",
                        offset="CLOSE_TODAY",
                        quantity=Decimal("3"),
                        price_type="MARKET",
                        status="FILLED",
                        filled_quantity=Decimal("3"),
                    ),
                ]
            )
            await session.execute(
                update(RollLeg)
                .where(RollLeg.id == leg.id)
                .values(order_id="strat-rb-1-r1")
            )
        submit = support.FakeSubmit()
        deps = support.make_deps(
            account_id=account_id,
            submit=submit,
            snapshot=support.build_snapshot(today="5", yesterday="0"),
        )

        await RollExecutor(deps).run_once()

        # 两轮共 5 手全部计入，腿已完成 → 只发开新，不重复平旧。
        assert [c.offset for c in submit.commands] == [Offset.OPEN]
        assert (await support.reload_plan(roll_db, PLAN)).status == "COMPLETED"


class TestTerminalZeroFill:
    async def test_rejected_reservation_retries_with_new_round(
        self, roll_db: Database
    ) -> None:
        account_id, plan_id = await _seed(roll_db, close_legs=["5"])
        legs = await support.load_legs(roll_db, plan_id)
        leg = legs[0]
        first = OrderCommand(
            instance_id="strat-rb-1",
            contract="rb2701",
            symbol="rb",
            direction=Direction.SHORT,
            offset=Offset.CLOSE_TODAY,
            quantity=Quantity(Decimal("5")),
            price_type=PriceType.MARKET,
            signal_id=order_signal_id(plan_id, leg, Offset.CLOSE_TODAY),
            account_id=account_id,
            round_id="rollr1",
        )
        async with roll_db.session() as session:
            session.add(
                Order(
                    order_id=executor._order_id_of(first),
                    idempotency_key=first.idempotency_key,
                    account_id=account_id,
                    instance_id="strat-rb-1",
                    signal_id=first.signal_id,
                    contract="rb2701",
                    symbol="rb",
                    direction="SHORT",
                    offset="CLOSE_TODAY",
                    quantity=Decimal("5"),
                    price_type="MARKET",
                    status="REJECTED",
                    filled_quantity=Decimal("0"),
                )
            )
        submit = support.FakeSubmit(results=[RuntimeError("socket timeout")])
        deps = support.make_deps(
            account_id=account_id,
            submit=submit,
            snapshot=support.build_snapshot(today="5", yesterday="0"),
        )
        runner = RollExecutor(deps)

        await runner.run_once()
        assert (await support.reload_plan(roll_db, PLAN)).attempts == 1

        await runner.run_once()
        # 0 成交终态计入失败 → attempts+1 → 新 round_id，不被幂等占位永久卡死。
        assert submit.commands[1].round_id == "rollr2"
        assert (await support.reload_plan(roll_db, PLAN)).status == "COMPLETED"


class TestAccountGates:
    async def test_retained_defers_without_orders(self, roll_db: Database) -> None:
        account_id, _ = await _seed(roll_db)
        submit = support.FakeSubmit()
        deps = support.make_deps(
            account_id=account_id, submit=submit, retained=True
        )

        await RollExecutor(deps).run_once()

        assert submit.commands == []
        plan = await support.reload_plan(roll_db, PLAN)
        assert plan.status == "WAITING_EXEC_BAR"
        assert await _risks(roll_db, RISK_RETAINED)

    async def test_disabled_account_cancels_before_close(
        self, roll_db: Database
    ) -> None:
        account_id, _ = await _seed(roll_db)
        submit = support.FakeSubmit()
        deps = support.make_deps(
            account_id=account_id, submit=submit, active=False, retained=False
        )

        await RollExecutor(deps).run_once()

        assert submit.commands == []
        plan = await support.reload_plan(roll_db, PLAN)
        assert plan.status == "CANCELLED"

    async def test_unreconciled_account_defers_open_only(
        self, roll_db: Database
    ) -> None:
        account_id, _ = await _seed(roll_db, close_legs=["5"])
        submit = support.FakeSubmit()
        deps = support.make_deps(
            account_id=account_id, submit=submit, reconciled=False
        )

        await RollExecutor(deps).run_once()

        # 平旧（reduce-only）可执行；开新必须等对账通过。
        assert [c.offset for c in submit.commands] == [
            Offset.CLOSE_TODAY,
            Offset.CLOSE_YESTERDAY,
        ]
        assert not any(c.offset is Offset.OPEN for c in submit.commands)
        plan = await support.reload_plan(roll_db, PLAN)
        assert plan.status == "CLOSE_FILLED"

    async def test_resync_incomplete_defers_everything(
        self, roll_db: Database
    ) -> None:
        account_id, _ = await _seed(roll_db)
        submit = support.FakeSubmit()
        deps = support.make_deps(
            account_id=account_id, submit=submit, resync_complete=False
        )

        await RollExecutor(deps).run_once()

        assert submit.commands == []
        # 已进入平旧阶段但订单在途：不重发，等投影/对账收敛。
        assert (await support.reload_plan(roll_db, PLAN)).status in (
            "CLOSE_SUBMITTED",
            "WAITING_EXEC_BAR",
        )

    async def test_missing_quote_defers(self, roll_db: Database) -> None:
        account_id, _ = await _seed(roll_db)
        submit = support.FakeSubmit()
        deps = support.make_deps(account_id=account_id, submit=submit)
        deps.tick_provider = lambda *_args: None  # type: ignore[assignment]

        await RollExecutor(deps).run_once()

        assert submit.commands == []
        assert await _risks(roll_db, "ROLL_QUOTE_UNAVAILABLE")


class TestExecutionBar:
    async def test_waits_when_target_in_future(self, roll_db: Database) -> None:
        account_id, _ = await _seed(
            roll_db, target=support.NOW + timedelta(hours=1)
        )
        submit = support.FakeSubmit()
        deps = support.make_deps(account_id=account_id, submit=submit)

        await RollExecutor(deps).run_once()

        assert submit.commands == []

    async def test_missed_bar_rolls_forward_with_risk(
        self, roll_db: Database
    ) -> None:
        account_id, _ = await _seed(roll_db)
        submit = support.FakeSubmit()
        deps = support.make_deps(
            account_id=account_id, submit=submit, in_window=False
        )

        await RollExecutor(deps).run_once()

        assert submit.commands == []
        plan = await support.reload_plan(roll_db, PLAN)
        assert plan.target_exec_bar_ts is not None
        assert plan.status == "WAITING_EXEC_BAR"
        assert await _risks(roll_db, RISK_EXEC_BAR_MISSED)


class TestRestartRecovery:
    async def test_reconciles_filled_order_without_resubmitting(
        self, roll_db: Database
    ) -> None:
        account_id, plan_id = await _seed(roll_db, close_legs=["2", "3"])
        legs = await support.load_legs(roll_db, plan_id)
        first = legs[0]
        # 模拟重启前已成交：腿有 order_id，订单投影已 FILLED 2 手。
        async with roll_db.session() as session:
            session.add(
                Order(
                    order_id="strat-rb-1-key",
                    idempotency_key="key-1",
                    account_id=account_id,
                    instance_id="strat-rb-1",
                    signal_id=order_signal_id(plan_id, first),
                    contract="rb2701",
                    symbol="rb",
                    direction="SHORT",
                    offset="CLOSE_TODAY",
                    quantity=Decimal("2"),
                    price_type="MARKET",
                    status="FILLED",
                    filled_quantity=Decimal("2"),
                )
            )
            await session.execute(
                update(RollLeg)
                .where(RollLeg.id == first.id)
                .values(order_id="strat-rb-1-key", status="SUBMITTED", attempts=1)
            )
        submit = support.FakeSubmit()
        deps = support.make_deps(
            account_id=account_id,
            submit=submit,
            snapshot=support.build_snapshot(today="0", yesterday="3"),
        )

        await RollExecutor(deps).run_once()

        # 第一腿已收敛不重发；只提交剩余（CLOSE_YESTERDAY 3 + OPEN 5）。
        assert [c.offset for c in submit.commands] == [
            Offset.CLOSE_YESTERDAY,
            Offset.OPEN,
        ]
        plan = await support.reload_plan(roll_db, PLAN)
        assert plan.status == "COMPLETED"

    async def test_inflight_order_blocks_resubmit(
        self, roll_db: Database
    ) -> None:
        account_id, plan_id = await _seed(roll_db, close_legs=["5"])
        legs = await support.load_legs(roll_db, plan_id)
        async with roll_db.session() as session:
            session.add(
                Order(
                    order_id="strat-rb-1-pending",
                    idempotency_key="key-pending",
                    account_id=account_id,
                    instance_id="strat-rb-1",
                    signal_id=order_signal_id(
                        plan_id, legs[0], Offset.CLOSE_TODAY
                    ),
                    contract="rb2701",
                    symbol="rb",
                    direction="SHORT",
                    offset="CLOSE_TODAY",
                    quantity=Decimal("5"),
                    price_type="MARKET",
                    status="SUBMITTED",
                    filled_quantity=Decimal("0"),
                )
            )
            await session.execute(
                update(RollLeg)
                .where(RollLeg.id == legs[0].id)
                .values(order_id="strat-rb-1-pending")
            )
        submit = support.FakeSubmit()
        deps = support.make_deps(account_id=account_id, submit=submit)

        await RollExecutor(deps).run_once()

        assert submit.commands == []
        # 已进入平旧阶段但订单在途：不重发，等投影/对账收敛。
        assert (await support.reload_plan(roll_db, PLAN)).status in (
            "CLOSE_SUBMITTED",
            "WAITING_EXEC_BAR",
        )

    async def test_stuck_order_becomes_manual_after_timeout(
        self, roll_db: Database
    ) -> None:
        account_id, plan_id = await _seed(roll_db, close_legs=["5"])
        legs = await support.load_legs(roll_db, plan_id)
        async with roll_db.session() as session:
            session.add(
                Order(
                    order_id="strat-rb-1-stuck",
                    idempotency_key="key-stuck",
                    account_id=account_id,
                    instance_id="strat-rb-1",
                    signal_id=order_signal_id(
                        plan_id, legs[0], Offset.CLOSE_TODAY
                    ),
                    contract="rb2701",
                    symbol="rb",
                    direction="SHORT",
                    offset="CLOSE_TODAY",
                    quantity=Decimal("5"),
                    price_type="MARKET",
                    status="SUBMITTED",
                    filled_quantity=Decimal("0"),
                    updated_at=support.NOW - timedelta(hours=2),
                )
            )
            await session.execute(
                update(RollLeg)
                .where(RollLeg.id == legs[0].id)
                .values(order_id="strat-rb-1-stuck")
            )
        submit = support.FakeSubmit()
        deps = support.make_deps(account_id=account_id, submit=submit)

        await RollExecutor(deps).run_once()

        assert submit.commands == []
        plan = await support.reload_plan(roll_db, PLAN)
        assert plan.status == "MANUAL_REQUIRED"


class TestAccountIsolation:
    async def test_two_accounts_do_not_cross(self, roll_db: Database) -> None:
        account_a, plan_a = await _seed(roll_db)
        owner_b, account_b = await support.seed_account(roll_db, username="roll-b")
        await support.seed_ownership(
            roll_db, account_id=account_b, symbol="rb", contract="rb2701"
        )
        await support.seed_plan(
            roll_db,
            plan_id="roll-bbbbbbbbbbbb",
            owner_id=owner_b,
            account_id=account_b,
        )
        submit = support.FakeSubmit()
        deps = support.make_deps(account_id=account_a, submit=submit)

        await RollExecutor(deps).run_once()

        assert all(c.account_id == account_a for c in submit.commands)
        assert (await support.reload_plan(roll_db, plan_a)).status == "COMPLETED"
        assert (
            await support.reload_plan(roll_db, "roll-bbbbbbbbbbbb")
        ).status == "WAITING_EXEC_BAR"


class TestEmptyLegPlan:
    async def test_zero_leg_plan_is_manual_not_completed(
        self, roll_db: Database
    ) -> None:
        """预检阻断计划（零腿）不得被空转标 COMPLETED（RC-G3 review P0）。"""
        owner_id, account_id = await support.seed_account(
            roll_db, username="roll-empty"
        )
        await support.seed_plan(
            roll_db,
            plan_id="roll-empty000001",
            owner_id=owner_id,
            account_id=account_id,
            planned_qty="0",
            open_qty="0",
            status="PROTECTIVE_REBUILDING",
        )
        submit = support.FakeSubmit()
        deps = support.make_deps(account_id=account_id, submit=submit)

        await RollExecutor(deps).run_once()

        assert submit.commands == []
        plan = await support.reload_plan(roll_db, "roll-empty000001")
        assert plan.status == "MANUAL_REQUIRED"
        assert plan.last_error == "NO_EXECUTABLE_LEGS"
        assert await _audits(roll_db, "roll.completed") == []


class TestRetryAudit:
    async def test_retry_audit_dedups_by_to_status(
        self, roll_db: Database
    ) -> None:
        """同一 actor+reason 的真实二次转换必须写审计（dedup_key 含 to_status）。"""
        owner_id, account_id = await support.seed_account(
            roll_db, username="roll-retry-audit"
        )
        await support.seed_ownership(
            roll_db, account_id=account_id, symbol="rb", contract="rb2701"
        )
        await support.seed_plan(
            roll_db,
            plan_id="roll-retryaudit1",
            owner_id=owner_id,
            account_id=account_id,
            status="MANUAL_REQUIRED",
        )
        first = await executor.retry_plan(
            "roll-retryaudit1", actor="ops", reason="same"
        )
        assert first["status"] == "CLOSE_SUBMITTED"

        async with roll_db.session() as session:
            plan = (
                await session.execute(
                    select(RollPlan).where(RollPlan.plan_id == "roll-retryaudit1")
                )
            ).scalar_one()
            await session.execute(
                update(RollLeg)
                .where(
                    RollLeg.plan_id == int(plan.id),
                    RollLeg.leg_type == "CLOSE_OLD",
                )
                .values(filled_qty=RollLeg.quantity)
            )
            await session.execute(
                update(RollPlan)
                .where(RollPlan.plan_id == "roll-retryaudit1")
                .values(status="MANUAL_REQUIRED")
            )

        second = await executor.retry_plan(
            "roll-retryaudit1", actor="ops", reason="same"
        )
        assert second["status"] == "OPEN_SUBMITTED"
        assert len(await _audits(roll_db, "roll.retry")) == 2
