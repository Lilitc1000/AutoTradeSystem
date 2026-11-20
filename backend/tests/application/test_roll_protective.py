"""换月保护单迁移（RC-G2）：价差、OCO 整组、非法价恢复旧单。

真实 PG + fake 下单；保护单创建走 ``protective_order_service`` 的受控入口。
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import select, update

from futures_trading.trading.application import protective_order_service
from futures_trading.trading.application import roll_executor as executor
from futures_trading.trading.application.roll_executor import (
    RollExecutor,
    manual_resolve_plan,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    ProtectiveOrder,
    RiskEvent,
    RollLeg,
    RollPlan,
    StrategyPositionOwnership,
)
from tests.support import roll as support

pytestmark = pytest.mark.asyncio

PLAN = "roll-protect0001"


@pytest.fixture
async def roll_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(executor, "database", db)
    monkeypatch.setattr(protective_order_service, "database", db)
    return db


async def _protectives(db: Database) -> list[ProtectiveOrder]:
    async with db.session() as session:
        return list(
            (
                await session.execute(
                    select(ProtectiveOrder).order_by(ProtectiveOrder.id)
                )
            ).scalars()
        )


async def _risks(db: Database, rule: str) -> list[RiskEvent]:
    async with db.session() as session:
        return list(
            (await session.execute(select(RiskEvent).where(RiskEvent.rule == rule))).scalars()
        )


async def _seed(
    db: Database,
    *,
    direction: str = "LONG",
    open_qty: str | None = None,
    reduced_qty: str = "0",
    protectives: list[tuple[str, str, str]],
) -> int:
    owner_id, account_id = await support.seed_account(db, username=f"roll-{PLAN}")
    await support.seed_ownership(
        db,
        account_id=account_id,
        symbol="rb",
        contract="rb2701",
        direction=direction,
    )
    rows = []
    for index, (kind, trigger, when) in enumerate(protectives):
        rows.append(
            await support.seed_protective(
                db,
                protective_id=f"po-old-{index}",
                owner_id=owner_id,
                account_id=account_id,
                kind=kind,
                trigger_price=trigger,
                trigger_when=when,
                direction=direction,
            )
        )
    await support.seed_plan(
        db,
        plan_id=PLAN,
        owner_id=owner_id,
        account_id=account_id,
        direction=direction,
        strategy_qty="5",
        open_qty=open_qty,
        reduced_qty=reduced_qty,
        protectives=rows,
    )
    return account_id


class TestPriceDelta:
    async def test_long_stop_and_take_profit_migrate_by_delta(
        self, roll_db: Database
    ) -> None:
        account_id = await _seed(
            roll_db,
            protectives=[
                ("STOP_LOSS", "2900", "LTE"),
                ("TAKE_PROFIT", "3200", "GTE"),
            ],
        )
        submit = support.FakeSubmit(avg="3100")
        deps = support.make_deps(account_id=account_id, submit=submit)

        await RollExecutor(deps).run_once()

        rows = await _protectives(roll_db)
        old = [row for row in rows if not row.roll_plan_id]
        new = [row for row in rows if row.roll_plan_id]
        assert {row.status for row in old} == {"CANCELLED"}
        assert all(row.error == "ROLL_PROTECTIVE_MIGRATED" for row in old)
        assert {row.status for row in new} == {"ARMED"}
        assert all(row.created_by == "roll" for row in new)
        assert all(row.roll_plan_id == PLAN for row in new)
        assert {row.contract for row in new} == {"rb2705"}
        assert all(row.quantity == Decimal("5") for row in new)
        by_kind = {row.kind: row for row in new}
        # 多头：旧止损 2900（基准 3000，差 −100）+ 新均价 3100 = 3000；
        #       旧止盈 3200（差 +200）+ 3100 = 3300。
        assert by_kind["STOP_LOSS"].trigger_price == Decimal("3000")
        assert by_kind["TAKE_PROFIT"].trigger_price == Decimal("3300")
        # OCO 整组：旧组两条腿迁移到同一个新组。
        assert len({row.oco_group for row in new}) == 1
        assert by_kind["STOP_LOSS"].oco_group != "oco-old"
        assert {
            row.roll_source_protective_id for row in new
        } == {"po-old-0", "po-old-1"}
        assert (
            await support.reload_plan(roll_db, PLAN)
        ).status == "COMPLETED"

    async def test_short_stop_migrates_by_delta(self, roll_db: Database) -> None:
        account_id = await _seed(
            roll_db,
            direction="SHORT",
            protectives=[("STOP_LOSS", "3100", "GTE")],
        )
        submit = support.FakeSubmit(avg="3100")
        deps = support.make_deps(
            account_id=account_id,
            submit=submit,
            snapshot=support.build_snapshot(direction="SHORT"),
        )

        await RollExecutor(deps).run_once()

        new = [row for row in await _protectives(roll_db) if row.roll_plan_id]
        assert len(new) == 1
        # 空头：旧止损 3100（基准 3000，差 +100）+ 新均价 3100 = 3200。
        assert new[0].trigger_price == Decimal("3200")
        assert new[0].position_direction == "SHORT"


class TestInvalidPrice:
    async def test_crossing_new_avg_restores_old_and_manual(
        self, roll_db: Database
    ) -> None:
        # 多头止损 3200、旧基准 3000 → 价差 +200；新均价 3000 → 3200
        # 高于新均价，止损方向非法 → 不迁移并恢复旧单。
        account_id = await _seed(
            roll_db, protectives=[("STOP_LOSS", "3200", "LTE")]
        )
        submit = support.FakeSubmit(avg="3000")
        deps = support.make_deps(account_id=account_id, submit=submit)

        await RollExecutor(deps).run_once()

        rows = await _protectives(roll_db)
        assert len(rows) == 1
        assert rows[0].protective_id == "po-old-0"
        assert rows[0].status == "ARMED"
        assert rows[0].error is None
        plan = await support.reload_plan(roll_db, PLAN)
        assert plan.status == "MANUAL_REQUIRED"
        assert await _risks(roll_db, "ROLL_PROTECTIVE_REBUILD_FAILED")
        # P0-3：重建失败期间旧仓已平、新仓裸奔 → 必须保持 ROLLING 门控，
        # 不能因为计划转人工就解除策略新开仓限制。
        ownership = await support.load_ownership(roll_db, account_id, "rb")
        assert ownership is not None
        assert ownership.rolling_plan_id == PLAN
        async with roll_db.session() as session:
            assert (
                await session.execute(
                    select(StrategyPositionOwnership).where(
                        StrategyPositionOwnership.account_id == account_id,
                        StrategyPositionOwnership.released_at.is_(None),
                    )
                )
            ).scalar_one().rolling_plan_id == PLAN
        # 人工确认后才解除门控。
        await manual_resolve_plan(PLAN, actor="tester", reason="线下已处理")
        ownership = await support.load_ownership(roll_db, account_id, "rb")
        assert ownership is not None
        assert ownership.rolling_plan_id is None


class TestReducedQuantity:
    async def test_rebuild_uses_actual_open_quantity(
        self, roll_db: Database
    ) -> None:
        account_id = await _seed(
            roll_db,
            open_qty="3",
            reduced_qty="2",
            protectives=[("STOP_LOSS", "2900", "LTE")],
        )
        submit = support.FakeSubmit(avg="3100")
        deps = support.make_deps(account_id=account_id, submit=submit)

        await RollExecutor(deps).run_once()

        new = [row for row in await _protectives(roll_db) if row.roll_plan_id]
        assert len(new) == 1
        assert new[0].quantity == Decimal("3")
        plan = await support.reload_plan(roll_db, PLAN)
        assert plan.open_filled == Decimal("3")
        assert plan.reduced_qty == Decimal("2")


class TestMultiRoundOpenAverage:
    async def test_two_round_open_prices_weighted_for_protective(
        self, roll_db: Database
    ) -> None:
        account_id = await _seed(
            roll_db, protectives=[("STOP_LOSS", "2900", "LTE")]
        )
        async with roll_db.session() as session:
            plan = (
                await session.execute(
                    select(RollPlan).where(RollPlan.plan_id == PLAN)
                )
            ).scalar_one()
            plan.status = "CLOSE_FILLED"
            plan.close_filled = Decimal("5")
            await session.execute(
                update(RollLeg)
                .where(
                    RollLeg.plan_id == int(plan.id),
                    RollLeg.leg_type == "CLOSE_OLD",
                )
                .values(filled_qty=Decimal("5"), status="FILLED")
            )
        submit = support.FakeSubmit(
            results=[support.fill("5", "2", avg="3100")], avg="3120"
        )
        deps = support.make_deps(account_id=account_id, submit=submit)
        runner = RollExecutor(deps)

        await runner.run_once()  # 首轮 2 手 @3100，部分成交
        await runner.run_once()  # 补 3 手 @3120

        new = [row for row in await _protectives(roll_db) if row.roll_plan_id]
        assert len(new) == 1
        # 全轮加权均价 = (2×3100 + 3×3120)/5 = 3112；价差 −100 → 3012。
        assert new[0].trigger_price == Decimal("3012")
        assert (await support.reload_plan(roll_db, PLAN)).status == "COMPLETED"


class TestRebuildIdempotent:
    async def test_existing_rebuilt_protective_is_not_duplicated(
        self, roll_db: Database
    ) -> None:
        owner_id, account_id = await support.seed_account(
            roll_db, username=f"roll-{PLAN}"
        )
        await support.seed_ownership(
            roll_db, account_id=account_id, symbol="rb", contract="rb2701"
        )
        old = await support.seed_protective(
            roll_db,
            protective_id="po-old-0",
            owner_id=owner_id,
            account_id=account_id,
        )
        await support.seed_plan(
            roll_db,
            plan_id=PLAN,
            owner_id=owner_id,
            account_id=account_id,
            protectives=[old],
        )
        async with roll_db.session() as session:
            session.add(
                ProtectiveOrder(
                    protective_id="po-already",
                    owner_id=owner_id,
                    account_id=account_id,
                    instance_id="strat-rb-1",
                    contract="rb2705",
                    symbol="rb",
                    position_direction="LONG",
                    kind="STOP_LOSS",
                    trigger_price=Decimal("3000"),
                    trigger_when="LTE",
                    quantity=Decimal("5"),
                    oco_group=f"{PLAN}-0",
                    status="ARMED",
                    created_by="roll",
                    roll_plan_id=PLAN,
                    roll_source_protective_id="po-old-0",
                )
            )
        submit = support.FakeSubmit(avg="3100")
        deps = support.make_deps(account_id=account_id, submit=submit)

        await RollExecutor(deps).run_once()

        new = [row for row in await _protectives(roll_db) if row.roll_plan_id]
        assert [row.protective_id for row in new] == ["po-already"]
