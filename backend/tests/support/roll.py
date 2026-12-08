"""RC-G2 换月执行测试共享构造器（tests/support，非 pytest 收集文件）。

只提供真实 PG 的最小数据装配与 fake 依赖，不含断言逻辑：
- 账号/实例/ownership/计划/腿；
- fake 下单出口（记录命令顺序）与柜台快照。
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select

from futures_trading.common.market_data_dto import Tick
from futures_trading.common.security import hash_password
from futures_trading.common.types import Price, Quantity
from futures_trading.trading.application.execution import ExecutionResult
from futures_trading.trading.application.execution.broker_position_snapshot import (
    SNAPSHOT_OK,
    BrokerPositionSnapshot,
)
from futures_trading.trading.application.execution.projections import DerivedPosition
from futures_trading.trading.application.roll import (
    RollAccountState,
    RollExecutionDeps,
)
from futures_trading.trading.domain.model.order import Offset
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    ProtectiveOrder,
    RollLeg,
    RollPlan,
    StrategyPositionOwnership,
    TradeAccount,
    WebUser,
)

LOCAL_TZ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 11, 20, 9, 31, tzinfo=LOCAL_TZ)
EVENT_TS = datetime(2026, 11, 20, 16, 30, tzinfo=LOCAL_TZ)


async def seed_account(
    db: Database,
    *,
    username: str,
    active: bool = True,
) -> tuple[int, int]:
    async with db.session() as session:
        user = WebUser(
            username=username,
            password_hash=hash_password("password8"),
            role="user",
        )
        session.add(user)
        await session.flush()
        account = TradeAccount(
            owner_id=user.id,
            name=username,
            broker_id="9999",
            user_id=username,
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://x",
            trade_front="tcp://x",
            is_active=active,
            environment="SIM",
        )
        session.add(account)
        await session.flush()
        return int(user.id), int(account.id)


async def seed_ownership(
    db: Database,
    *,
    account_id: int,
    symbol: str,
    contract: str,
    instance_id: str = "strat-rb-1",
    direction: str = "LONG",
    remaining: str = "5",
    opened: str | None = None,
    rolling_plan_id: str | None = None,
) -> None:
    async with db.session() as session:
        session.add(
            StrategyPositionOwnership(
                instance_id=instance_id,
                account_id=account_id,
                symbol=symbol,
                contract=contract,
                direction=direction,
                rule_id="r1",
                opened_qty=Decimal(opened or remaining),
                remaining_qty=Decimal(remaining),
                rolling_plan_id=rolling_plan_id,
                acquired_at=NOW,
            )
        )


async def seed_plan(
    db: Database,
    *,
    plan_id: str,
    owner_id: int,
    account_id: int,
    symbol: str = "rb",
    old_contract: str = "rb2701",
    new_contract: str = "rb2705",
    direction: str = "LONG",
    strategy_qty: str = "5",
    manual_qty: str = "0",
    planned_qty: str | None = None,
    open_qty: str | None = None,
    reduced_qty: str = "0",
    status: str = "WAITING_EXEC_BAR",
    target: datetime | None = None,
    close_legs: list[str] | None = None,
    protectives: list[ProtectiveOrder] | None = None,
) -> tuple[RollPlan, list[RollLeg]]:
    """直接落计划/腿（不经过 detector），便于精确控制阶段与数量。

    ``protectives`` 提供时自动生成 PROTECTIVE_CANCEL + PROTECTIVE_REBUILD 腿
    （rebuild 的 cost_basis 取旧仓基准价 ``3000``）。
    """
    strategy = Decimal(strategy_qty)
    manual = Decimal(manual_qty)
    planned = Decimal(planned_qty) if planned_qty is not None else strategy + manual
    open_total = Decimal(open_qty) if open_qty is not None else planned
    close_split = close_legs or ([str(planned)] if planned > 0 else [])
    async with db.session() as session:
        plan = RollPlan(
            plan_id=plan_id,
            owner_id=owner_id,
            account_id=account_id,
            symbol=symbol,
            old_contract=old_contract,
            new_contract=new_contract,
            direction=direction,
            trigger_source="validated_event",
            status=status,
            ownership_kind=(
                "MIXED" if strategy > 0 and manual > 0 else ("STRATEGY" if strategy > 0 else "MANUAL")
            ),
            planned_qty=planned,
            strategy_qty=strategy,
            manual_qty=manual,
            external_qty=Decimal("0"),
            cost_unknown_qty=Decimal("0"),
            reduced_qty=Decimal(reduced_qty),
            close_filled=Decimal("0"),
            open_filled=Decimal("0"),
            cost_basis_source="OWNERSHIP" if strategy > 0 else "TRADES",
            cost_basis_price=Decimal("3000"),
            event_ts=EVENT_TS,
            decision_ts=EVENT_TS,
            target_exec_bar_ts=target or (NOW - timedelta(minutes=1)),
            detected_at=EVENT_TS,
        )
        session.add(plan)
        await session.flush()
        legs: list[RollLeg] = []
        for seq, quantity in enumerate(close_split):
            legs.append(
                RollLeg(
                    plan_id=int(plan.id),
                    leg_group="STRATEGY" if strategy > 0 else "MANUAL",
                    leg_type="CLOSE_OLD",
                    seq=seq,
                    contract=old_contract,
                    direction=direction,
                    quantity=Decimal(quantity),
                    filled_qty=Decimal("0"),
                    status="PENDING",
                )
            )
        if open_total > 0:
            strategy_open = min(strategy, open_total)
            manual_open = open_total - strategy_open
            add_seq = 0
            if strategy_open > 0:
                legs.append(
                    RollLeg(
                        plan_id=int(plan.id),
                        leg_group="STRATEGY",
                        leg_type="OPEN_NEW",
                        seq=add_seq,
                        contract=new_contract,
                        direction=direction,
                        quantity=strategy_open,
                        filled_qty=Decimal("0"),
                        status="PENDING",
                    )
                )
                add_seq += 1
            if manual_open > 0:
                legs.append(
                    RollLeg(
                        plan_id=int(plan.id),
                        leg_group="MANUAL",
                        leg_type="OPEN_NEW",
                        seq=add_seq,
                        contract=new_contract,
                        direction=direction,
                        quantity=manual_open,
                        filled_qty=Decimal("0"),
                        status="PENDING",
                    )
                )
        for index, protective in enumerate(protectives or []):
            legs.append(
                RollLeg(
                    plan_id=int(plan.id),
                    leg_group=(
                        "STRATEGY" if protective.instance_id else "MANUAL"
                    ),
                    leg_type="PROTECTIVE_CANCEL",
                    seq=index,
                    contract=old_contract,
                    direction=direction,
                    quantity=Decimal(protective.quantity),
                    filled_qty=Decimal("0"),
                    protective_id=protective.protective_id,
                    status="PENDING",
                )
            )
        for index, protective in enumerate(protectives or []):
            legs.append(
                RollLeg(
                    plan_id=int(plan.id),
                    leg_group=(
                        "STRATEGY" if protective.instance_id else "MANUAL"
                    ),
                    leg_type="PROTECTIVE_REBUILD",
                    seq=index,
                    contract=new_contract,
                    direction=direction,
                    quantity=Decimal(protective.quantity),
                    filled_qty=Decimal("0"),
                    cost_basis_source=(
                        "OWNERSHIP" if protective.instance_id else "TRADES"
                    ),
                    cost_basis_price=Decimal("3000"),
                    protective_id=protective.protective_id,
                    status="PENDING",
                )
            )
        session.add_all(legs)
        await session.flush()
    return plan, legs


async def seed_protective(
    db: Database,
    *,
    protective_id: str,
    owner_id: int,
    account_id: int,
    contract: str = "rb2701",
    symbol: str = "rb",
    kind: str = "STOP_LOSS",
    trigger_price: str = "2900",
    trigger_when: str = "LTE",
    quantity: str = "5",
    direction: str = "LONG",
    instance_id: str | None = "strat-rb-1",
    oco_group: str | None = "oco-old",
    status: str = "ARMED",
) -> ProtectiveOrder:
    async with db.session() as session:
        row = ProtectiveOrder(
            protective_id=protective_id,
            owner_id=owner_id,
            account_id=account_id,
            instance_id=instance_id,
            contract=contract,
            symbol=symbol,
            position_direction=direction,
            kind=kind,
            trigger_price=Decimal(trigger_price),
            trigger_when=trigger_when,
            quantity=Decimal(quantity),
            oco_group=oco_group,
            status=status,
            created_by="strategy",
        )
        session.add(row)
        await session.flush()
        return row


def build_snapshot(
    *,
    contract: str = "rb2701",
    direction: str = "LONG",
    quantity: str = "5",
    today: str = "2",
    yesterday: str = "3",
    avg_price: str | None = "3000",
    state: str = SNAPSHOT_OK,
) -> BrokerPositionSnapshot:
    positions = [
        DerivedPosition(
            instance_id="broker",
            contract=contract,
            symbol="".join(ch for ch in contract if not ch.isdigit()),
            direction=direction,
            quantity=Decimal(quantity),
            today_quantity=Decimal(today),
            yesterday_quantity=Decimal(yesterday),
            avg_price=Decimal(avg_price) if avg_price is not None else None,
        )
    ]
    return BrokerPositionSnapshot(positions, state)


def tick(contract: str = "rb2701", price: str = "3000") -> Tick:
    return Tick(symbol="".join(ch for ch in contract if not ch.isdigit()), ts=NOW, last_price=Price(Decimal(price)))


class FakeSubmit:
    """假下单出口：按队列返回结果，并记录全部命令顺序。"""

    def __init__(
        self,
        results: list[Any] | None = None,
        *,
        zero_close: bool = False,
        avg: str = "3100",
    ) -> None:
        self.results: deque[Any] = deque(results or [])
        self.commands: list[Any] = []
        self.zero_close = zero_close
        self.avg = avg

    async def __call__(self, command: Any) -> ExecutionResult:
        self.commands.append(command)
        if self.results:
            item = self.results.popleft()
            if isinstance(item, Exception):
                raise item
            if isinstance(item, ExecutionResult):
                return item
            raise AssertionError(f"不支持的 fake 结果: {item!r}")
        if self.zero_close and command.offset is not Offset.OPEN:
            return fill(str(command.quantity), "0")
        filled = Decimal(command.quantity)
        return ExecutionResult(
            requested=command.quantity,
            filled=Quantity(filled),
            remaining=Quantity(Decimal("0")),
            attempts=1,
            avg_price=Price(Decimal(self.avg)),
            completed=True,
        )


def fill(
    requested: str,
    filled: str,
    *,
    avg: str | None = "3100",
    rejected: bool = False,
) -> ExecutionResult:
    remaining = Decimal(requested) - Decimal(filled)
    return ExecutionResult(
        requested=Quantity(Decimal(requested)),
        filled=Quantity(Decimal(filled)),
        remaining=Quantity(max(remaining, Decimal("0"))),
        attempts=1,
        avg_price=Price(Decimal(avg)) if avg is not None else None,
        completed=remaining <= Decimal("0"),
        rejected=rejected,
    )


def make_deps(
    *,
    account_id: int,
    submit: FakeSubmit,
    snapshot: BrokerPositionSnapshot | None = None,
    active: bool = True,
    retained: bool = False,
    reconciled: bool = True,
    resync_complete: bool = True,
    in_window: bool = True,
    now: datetime = NOW,
) -> RollExecutionDeps:
    def _tick(_contract: str, _account: int | None) -> Tick:
        return tick()

    async def _snapshot(_account_id: int) -> BrokerPositionSnapshot:
        return snapshot or build_snapshot()

    return RollExecutionDeps(
        accounts={
            account_id: RollAccountState(
                account_id=account_id,
                active=active,
                retained=retained,
                reconciled=reconciled,
                resync_complete=resync_complete,
            )
        },
        submit=submit,
        tick_provider=_tick,
        now=lambda: now,
        broker_snapshot=_snapshot,
        in_window=(lambda *_: True) if in_window else (lambda *_: False),
        max_attempts=3,
    )


async def load_legs(db: Database, plan_id: str) -> list[RollLeg]:
    async with db.session() as session:
        plan = (
            await session.execute(select(RollPlan).where(RollPlan.plan_id == plan_id))
        ).scalar_one()
        rows = await session.execute(
            select(RollLeg)
            .where(RollLeg.plan_id == int(plan.id))
            .order_by(RollLeg.id)
        )
        return list(rows.scalars())


async def reload_plan(db: Database, plan_id: str) -> RollPlan:
    async with db.session() as session:
        return (
            await session.execute(select(RollPlan).where(RollPlan.plan_id == plan_id))
        ).scalar_one()


async def load_ownership(db: Database, account_id: int, symbol: str) -> StrategyPositionOwnership | None:
    async with db.session() as session:
        return (
            await session.execute(
                select(StrategyPositionOwnership).where(
                    StrategyPositionOwnership.account_id == account_id,
                    StrategyPositionOwnership.symbol == symbol,
                )
            )
        ).scalar_one_or_none()
