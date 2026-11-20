"""换月 ownership 迁移与策略门控（RC-G2）。

真实 PG + fake 下单；覆盖平旧不递减、开新迁移、缩量 FLAT、手工仓不建
ownership 与 ``ROLL_IN_PROGRESS`` 门控。
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from futures_trading.trading.application import protective_order_service
from futures_trading.trading.application import roll_executor as executor
from futures_trading.trading.application.roll_executor import RollExecutor
from futures_trading.trading.application.strategy_live_runtime import (
    ROLL_IN_PROGRESS,
    CodeLiveRuntime,
    IrLiveRuntime,
)
from futures_trading.trading.application.strategy_live_store import rolling_symbols
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    RollLeg,
    RollPlan,
    StrategyPositionOwnership,
)
from tests.support import roll as support

pytestmark = pytest.mark.asyncio

PLAN = "roll-owner000001"


@pytest.fixture
async def roll_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(executor, "database", db)
    monkeypatch.setattr(protective_order_service, "database", db)
    return db


async def _mark_plan(
    db: Database,
    *,
    status: str,
    close_filled: str = "0",
    open_filled: str = "0",
) -> None:
    async with db.session() as session:
        await session.execute(
            update(RollPlan)
            .where(RollPlan.plan_id == PLAN)
            .values(
                status=status,
                close_filled=Decimal(close_filled),
                open_filled=Decimal(open_filled),
            )
        )


async def _fill_legs(
    db: Database, *, close: str | None = None, open_filled: str | None = None
) -> None:
    async with db.session() as session:
        legs = list(
            (
                await session.execute(
                    select(RollLeg).where(RollLeg.plan_id.in_(select(RollPlan.id)))
                )
            ).scalars()
        )
        for leg in legs:
            if leg.leg_type == "CLOSE_OLD" and close is not None:
                leg.filled_qty = Decimal(close)
                leg.status = "FILLED"
            if leg.leg_type == "OPEN_NEW" and open_filled is not None:
                leg.filled_qty = Decimal(open_filled)
                leg.status = (
                    "FILLED"
                    if Decimal(open_filled) >= Decimal(leg.quantity)
                    else "PARTIAL"
                )


class TestCloseDoesNotDecrement:
    async def test_close_only_accumulates_closed_for_roll(
        self, roll_db: Database
    ) -> None:
        owner_id, account_id = await support.seed_account(
            roll_db, username=f"roll-{PLAN}"
        )
        await support.seed_ownership(
            roll_db, account_id=account_id, symbol="rb", contract="rb2701"
        )
        await support.seed_plan(
            roll_db,
            plan_id=PLAN,
            owner_id=owner_id,
            account_id=account_id,
            strategy_qty="5",
            close_legs=["5"],
        )
        submit = support.FakeSubmit()
        # 对账未通过：平旧可执行，开新延后 → 停在 CLOSE_FILLED。
        deps = support.make_deps(
            account_id=account_id, submit=submit, reconciled=False
        )

        await RollExecutor(deps).run_once()

        ownership = await support.load_ownership(roll_db, account_id, "rb")
        assert ownership is not None
        assert ownership.contract == "rb2701"
        assert ownership.remaining_qty == Decimal("5")
        assert ownership.closed_for_roll_qty == Decimal("5")
        assert ownership.rolling_plan_id == PLAN
        assert ownership.released_at is None

    async def test_open_migrates_contract_and_quantity(
        self, roll_db: Database
    ) -> None:
        owner_id, account_id = await support.seed_account(
            roll_db, username=f"roll-{PLAN}"
        )
        await support.seed_ownership(
            roll_db, account_id=account_id, symbol="rb", contract="rb2701"
        )
        await support.seed_plan(
            roll_db,
            plan_id=PLAN,
            owner_id=owner_id,
            account_id=account_id,
            strategy_qty="5",
            close_legs=["5"],
        )
        submit = support.FakeSubmit()
        deps = support.make_deps(account_id=account_id, submit=submit)

        await RollExecutor(deps).run_once()

        ownership = await support.load_ownership(roll_db, account_id, "rb")
        assert ownership is not None
        assert ownership.contract == "rb2705"
        assert ownership.remaining_qty == Decimal("5")
        assert ownership.closed_for_roll_qty == Decimal("0")
        assert ownership.rolling_plan_id is None
        assert ownership.released_at is None
        assert (await support.reload_plan(roll_db, PLAN)).status == "COMPLETED"


class TestReducedAndManual:
    async def test_partial_open_migrates_actual_quantity_and_manual(
        self, roll_db: Database
    ) -> None:
        owner_id, account_id = await support.seed_account(
            roll_db, username=f"roll-{PLAN}"
        )
        await support.seed_ownership(
            roll_db, account_id=account_id, symbol="rb", contract="rb2701"
        )
        await support.seed_plan(
            roll_db,
            plan_id=PLAN,
            owner_id=owner_id,
            account_id=account_id,
            strategy_qty="5",
            close_legs=["5"],
        )
        await _mark_plan(roll_db, status="CLOSE_FILLED", close_filled="5")
        await _fill_legs(roll_db, close="5", open_filled="3")
        deps = support.make_deps(
            account_id=account_id, submit=support.FakeSubmit()
        )

        await RollExecutor(deps).run_once()

        ownership = await support.load_ownership(roll_db, account_id, "rb")
        assert ownership is not None
        assert ownership.contract == "rb2705"
        assert ownership.remaining_qty == Decimal("3")
        assert ownership.rolling_plan_id is None
        plan = await support.reload_plan(roll_db, PLAN)
        assert plan.status == "MANUAL_REQUIRED"
        assert plan.open_filled == Decimal("3")

    async def test_zero_open_releases_ownership_with_roll_flat(
        self, roll_db: Database
    ) -> None:
        owner_id, account_id = await support.seed_account(
            roll_db, username=f"roll-{PLAN}"
        )
        await support.seed_ownership(
            roll_db, account_id=account_id, symbol="rb", contract="rb2701"
        )
        await support.seed_plan(
            roll_db,
            plan_id=PLAN,
            owner_id=owner_id,
            account_id=account_id,
            strategy_qty="5",
            close_legs=["5"],
            open_qty="0",
            reduced_qty="5",
        )
        await _mark_plan(roll_db, status="CLOSE_FILLED", close_filled="5")
        await _fill_legs(roll_db, close="5")
        deps = support.make_deps(
            account_id=account_id, submit=support.FakeSubmit()
        )

        await RollExecutor(deps).run_once()

        ownership = await support.load_ownership(roll_db, account_id, "rb")
        assert ownership is not None
        assert ownership.released_at is not None
        assert ownership.release_reason == "ROLL_FLAT"
        assert ownership.rolling_plan_id is None
        assert (await support.reload_plan(roll_db, PLAN)).status == "COMPLETED"

    async def test_manual_only_plan_creates_no_ownership(
        self, roll_db: Database
    ) -> None:
        owner_id, account_id = await support.seed_account(
            roll_db, username=f"roll-{PLAN}"
        )
        await support.seed_plan(
            roll_db,
            plan_id=PLAN,
            owner_id=owner_id,
            account_id=account_id,
            strategy_qty="0",
            manual_qty="5",
            close_legs=["5"],
        )
        deps = support.make_deps(
            account_id=account_id, submit=support.FakeSubmit()
        )

        await RollExecutor(deps).run_once()

        async with roll_db.session() as session:
            rows = list(
                (
                    await session.execute(select(StrategyPositionOwnership))
                ).scalars()
            )
        assert rows == []
        assert (await support.reload_plan(roll_db, PLAN)).status == "COMPLETED"


class TestStrategyGate:
    async def test_runtime_rejects_open_and_close_while_rolling(self) -> None:
        for runtime_class in (IrLiveRuntime, CodeLiveRuntime):
            runtime = object.__new__(runtime_class)
            runtime._rolling_symbols = frozenset()  # type: ignore[attr-defined]
            runtime.set_rolling_symbols({"rb"})  # type: ignore[attr-defined]
            intent = SimpleNamespace(symbol="rb")
            bar = SimpleNamespace(volume=Decimal("1"), open=Decimal("3000"))
            assert (
                runtime._execution_blocked_reason(intent, bar)  # type: ignore[attr-defined,arg-type]
                == ROLL_IN_PROGRESS
            )
            runtime.set_rolling_symbols(set())  # type: ignore[attr-defined]
            assert runtime._rolling_symbols == frozenset()  # type: ignore[attr-defined]

    async def test_store_lists_rolling_symbols(self, roll_db: Database) -> None:
        _, account_id = await support.seed_account(
            roll_db, username=f"roll-{PLAN}"
        )
        await support.seed_ownership(
            roll_db,
            account_id=account_id,
            symbol="rb",
            contract="rb2701",
            rolling_plan_id=PLAN,
        )
        async with roll_db.session() as session:
            assert await rolling_symbols(session, "strat-rb-1", account_id) == frozenset(
                {"rb"}
            )
        async with roll_db.session() as session:
            await session.execute(
                update(StrategyPositionOwnership).values(rolling_plan_id=None)
            )
        async with roll_db.session() as session:
            assert await rolling_symbols(session, "strat-rb-1", account_id) == frozenset()
