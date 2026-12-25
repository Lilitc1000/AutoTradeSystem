"""滚动名单 live 验收 W-RU-11 / W-RU-13：exit-only 释放判据（INV-RU-10）与 CTP 持久订阅需求。

- 释放只看本实例 + 当前绑定 account 的 ownership/positions/intents/orders/outbox/保护单；
  其他策略/手工仓不阻塞释放，也不作为本实例清仓证据；
- 释放后 ``strategy_contracts`` 移除该合约，``position/protective/pending`` demand 仍保留；
- 释放幂等（唯一键 + revision 单调）；staged 新成员提前进入 strategy demand。
"""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select

from futures_trading.trading.application.strategy.universe import instance as universe_instance
from futures_trading.trading.application.strategy.universe import live_state
from futures_trading.trading.infrastructure.ctp.subscription_manager import (
    CtpDemandCollector,
    DatabaseSourceReader,
)
from futures_trading.trading.infrastructure.persistence import database as database_module
from futures_trading.trading.infrastructure.persistence import models
from tests.processes._universe_live_support import (
    AS_OF,
    EFFECTIVE,
    activate_instance,
    create_auto_code_instance,
    make_account,
    make_user,
    seed_snapshot,
)
from tests.support.strategy_db import patch_strategy_service_db

pytestmark = [pytest.mark.asyncio, pytest.mark.db]

ACCOUNT_ID = 77
SYMBOL = "i"
CONTRACT = "i2605"
NOW = datetime(2026, 1, 12, 9, 0)  # 周一（E）盘中


class _DemandRedis:
    def __init__(self, values: dict[str, str]) -> None:
        self.values = values

    async def get(self, key: str) -> str | None:
        return self.values.get(key)


@pytest.fixture
async def demand_db(db: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    patch_strategy_service_db(monkeypatch, db)
    monkeypatch.setattr(database_module, "database", db)
    return db


async def _seed_demand_instance(db: Any, *, username: str, name: str, create_account: bool = True) -> tuple[Any, str]:
    user = await make_user(db, username)
    iid = await create_auto_code_instance(db, user, name=name)
    if create_account:
        await make_account(db, ACCOUNT_ID, owner_id=int(user.id))
    await activate_instance(db, iid, account_id=ACCOUNT_ID)
    return user, iid


async def _apply_initial_with_exit_only(db: Any, iid: str) -> None:
    """落初始生效名单 active=[rb] + exit_only=[i]（模拟一次移出已生效）。"""
    await seed_snapshot(db, as_of=AS_OF, effective=EFFECTIVE, members=("rb",))
    assert await live_state.restore_initial_seed(iid, now=datetime(2026, 1, 12, 10, 0), trading_day=EFFECTIVE)
    async with db.session() as session:
        state = await session.get(models.StrategyInstanceUniverse, iid)
        instance = (
            await session.execute(select(models.StrategyInstance).where(models.StrategyInstance.instance_id == iid))
        ).scalar_one()
        assert state is not None and state.current_application_id is not None
        app = await session.get(models.StrategyInstanceUniverseApplication, state.current_application_id)
        assert app is not None
        app.applied_exit_only = [SYMBOL]
        state.exit_only_symbols = [SYMBOL]
        instance.subscriptions = live_state.subscriptions_for_symbols(instance, {"rb", SYMBOL})


async def _reader(redis: _DemandRedis | None = None) -> DatabaseSourceReader:
    return DatabaseSourceReader(
        redis_client=redis or _DemandRedis({}),
        prefix="ats",
        main_contract=lambda symbol: f"{symbol}2605",
    )


# ---------------------------------------------------------------------- 释放判据
async def test_release_requires_flat_and_no_active_orders_or_outbox(demand_db: Any) -> None:
    _user, iid = await _seed_demand_instance(demand_db, username="u-rel-block", name="auto-rel-block")
    await _apply_initial_with_exit_only(demand_db, iid)
    reader = await _reader()
    # 已移出且仍需行情：exit-only 进 strategy demand。
    assert await reader.strategy_contracts(ACCOUNT_ID) == frozenset({"rb2605", "i2605"})

    async def blockers() -> list[str]:
        async with demand_db.session() as session:
            return await live_state.exit_only_release_blockers(
                session, instance_id=iid, account_id=ACCOUNT_ID, symbol=SYMBOL
            )

    async def release() -> list[dict[str, Any]]:
        return await live_state.release_exit_only_symbols(iid, ACCOUNT_ID, now=NOW)

    # 本实例活动 ownership → 保留订阅。
    async with demand_db.session() as session:
        ownership = models.StrategyPositionOwnership(
            instance_id=iid,
            account_id=ACCOUNT_ID,
            symbol=SYMBOL,
            contract=CONTRACT,
            direction="LONG",
            rule_id="demo",
            opened_qty=Decimal("1"),
            remaining_qty=Decimal("1"),
            reserved_qty=Decimal("0"),
            acquired_at=datetime(2026, 1, 9, 14, 0),
        )
        session.add(ownership)
    assert "OWNERSHIP_ACTIVE" in await blockers()
    assert await release() == []
    async with demand_db.session() as session:
        ownership_row = (
            await session.execute(
                select(models.StrategyPositionOwnership).where(models.StrategyPositionOwnership.instance_id == iid)
            )
        ).scalar_one()
        ownership_row.released_at = datetime(2026, 1, 12, 8, 0)
    assert await blockers() == []

    # PENDING/EXECUTING/UNKNOWN intent → 保留（未知/未终态不可确认）。
    for status in ("PENDING", "EXECUTING", "UNKNOWN"):
        async with demand_db.session() as session:
            session.add(
                models.StrategyOrderIntent(
                    intent_id=f"intent-{status}",
                    intent_key=f"key-{status}",
                    instance_id=iid,
                    account_id=ACCOUNT_ID,
                    rule_id="demo",
                    symbol=SYMBOL,
                    contract=CONTRACT,
                    action="OPEN",
                    direction="LONG",
                    quantity_mode="RISK",
                    signal_bar_close_ts=datetime(2026, 1, 9, 14, 0),
                    signal_bar_close=Decimal("800"),
                    signal_timeframe="15m",
                    execution_timeframe="1m",
                    execution_open_ts=datetime(2026, 1, 9, 14, 1),
                    status=status,
                )
            )
        assert "INTENT_ACTIVE" in await blockers(), status
        assert await release() == []
        async with demand_db.session() as session:
            row = (
                await session.execute(
                    select(models.StrategyOrderIntent).where(models.StrategyOrderIntent.intent_id == f"intent-{status}")
                )
            ).scalar_one()
            row.status = "CANCELLED"
    assert await blockers() == []

    # 未终态订单 / outbox / 活动保护单 / 本实例持仓投影 → 逐项保留。
    async with demand_db.session() as session:
        session.add(
            models.Order(
                order_id="order-i-1",
                idempotency_key="idem-i-1",
                account_id=ACCOUNT_ID,
                instance_id=iid,
                contract=CONTRACT,
                symbol=SYMBOL,
                direction="LONG",
                offset="OPEN",
                quantity=Decimal("1"),
                price_type="LIMIT",
                status="SUBMITTED",
                filled_quantity=Decimal("0"),
            )
        )
    assert "ORDER_ACTIVE" in await blockers()
    assert await release() == []
    async with demand_db.session() as session:
        order = (await session.execute(select(models.Order).where(models.Order.order_id == "order-i-1"))).scalar_one()
        order.status = "CANCELLED"
    assert await blockers() == []

    async with demand_db.session() as session:
        session.add(
            models.OrderOutbox(
                outbox_id="outbox-i-1",
                source="STRATEGY",
                account_id=ACCOUNT_ID,
                instance_id=iid,
                idempotency_key="outbox-idem-i-1",
                order_id="order-i-1",
                contract=CONTRACT,
                symbol=SYMBOL,
                direction="LONG",
                offset="OPEN",
                quantity=Decimal("1"),
                payload={"order_id": "order-i-1"},
                status="PUBLISHED",
                expires_at=datetime(2026, 1, 12, 10, 0),
            )
        )
    assert "OUTBOX_ACTIVE" in await blockers()
    assert await release() == []
    async with demand_db.session() as session:
        outbox = (
            await session.execute(select(models.OrderOutbox).where(models.OrderOutbox.outbox_id == "outbox-i-1"))
        ).scalar_one()
        outbox.status = "ACKED"
    assert await blockers() == []

    async with demand_db.session() as session:
        user = (
            await session.execute(select(models.WebUser).where(models.WebUser.username == "u-rel-block"))
        ).scalar_one()
        session.add(
            models.ProtectiveOrder(
                protective_id="prot-i-1",
                owner_id=int(user.id),
                account_id=ACCOUNT_ID,
                instance_id=iid,
                contract=CONTRACT,
                symbol=SYMBOL,
                position_direction="LONG",
                kind="STOP_LOSS",
                trigger_price=Decimal("700"),
                trigger_when="LTE",
                quantity=Decimal("1"),
                status="ARMED",
                created_by="system",
            )
        )
    assert "PROTECTIVE_ACTIVE" in await blockers()
    assert await release() == []
    async with demand_db.session() as session:
        prot = (
            await session.execute(
                select(models.ProtectiveOrder).where(models.ProtectiveOrder.protective_id == "prot-i-1")
            )
        ).scalar_one()
        prot.status = "CANCELLED"
    assert await blockers() == []

    # 本实例 positions 投影仍有正仓 → 不可释放。
    async with demand_db.session() as session:
        session.add(
            models.Position(
                instance_id=iid,
                contract=CONTRACT,
                direction="LONG",
                quantity=Decimal("1"),
                avg_price=Decimal("800"),
            )
        )
    assert "POSITION_OPEN" in await blockers()
    assert await release() == []
    async with demand_db.session() as session:
        pos = (
            await session.execute(
                select(models.Position).where(models.Position.instance_id == iid, models.Position.contract == CONTRACT)
            )
        ).scalar_one()
        pos.quantity = Decimal("0")
    assert await blockers() == []
    # 仍未释放（以上都只是阻塞项清除；exit-only 订阅保持）。
    assert await reader.strategy_contracts(ACCOUNT_ID) == frozenset({"rb2605", "i2605"})


async def test_release_ignores_other_strategy_manual_positions_and_keeps_other_demand(demand_db: Any) -> None:
    _user, iid = await _seed_demand_instance(demand_db, username="u-rel-other", name="auto-rel-other")
    other_user, other_iid = await _seed_demand_instance(
        demand_db, username="u-rel-other2", name="auto-rel-other2", create_account=False
    )
    await _apply_initial_with_exit_only(demand_db, iid)
    # 其他策略（同 account/同 symbol）有仓 + 手工/其他策略保护单/挂单：不阻塞本实例释放。
    async with demand_db.session() as session:
        session.add_all(
            [
                models.Position(
                    instance_id=other_iid,
                    contract=CONTRACT,
                    direction="LONG",
                    quantity=Decimal("2"),
                    avg_price=Decimal("800"),
                ),
                models.Order(
                    order_id="order-other-1",
                    idempotency_key="idem-other-1",
                    account_id=ACCOUNT_ID,
                    instance_id=other_iid,
                    contract=CONTRACT,
                    symbol=SYMBOL,
                    direction="LONG",
                    offset="OPEN",
                    quantity=Decimal("1"),
                    price_type="LIMIT",
                    status="SUBMITTED",
                    filled_quantity=Decimal("0"),
                ),
                models.ProtectiveOrder(
                    protective_id="prot-other-1",
                    owner_id=int(other_user.id),
                    account_id=ACCOUNT_ID,
                    instance_id=other_iid,
                    contract=CONTRACT,
                    symbol=SYMBOL,
                    position_direction="LONG",
                    kind="STOP_LOSS",
                    trigger_price=Decimal("700"),
                    trigger_when="LTE",
                    quantity=Decimal("2"),
                    status="ARMED",
                    created_by="system",
                ),
            ]
        )
    # staged 新成员提前进入 strategy demand（预置订阅，不等于生效）。
    async with demand_db.session() as session:
        state = await session.get(models.StrategyInstanceUniverse, iid)
        instance = (
            await session.execute(select(models.StrategyInstance).where(models.StrategyInstance.instance_id == iid))
        ).scalar_one()
        assert state is not None
        state.staged_members = ["cu"]
        instance.subscriptions = live_state.subscriptions_for_symbols(instance, {"rb", SYMBOL, "cu"})
    reader = await _reader(
        _DemandRedis(
            {"ats:trade:broker_positions:77": json.dumps({"positions": [{"InstrumentID": CONTRACT, "Position": 3}]})}
        )
    )
    assert await reader.strategy_contracts(ACCOUNT_ID) == frozenset({"rb2605", "i2605", "cu2605"})
    async with demand_db.session() as session:
        state = await session.get(models.StrategyInstanceUniverse, iid)
        instance = (
            await session.execute(select(models.StrategyInstance).where(models.StrategyInstance.instance_id == iid))
        ).scalar_one()
        assert state is not None
        state.staged_members = []
        instance.subscriptions = live_state.subscriptions_for_symbols(instance, {"rb", SYMBOL})

    # 释放成功：不要求账号级柜台持仓为 0，也不被其他策略仓/挂单/保护单阻塞。
    released = await live_state.release_exit_only_symbols(iid, ACCOUNT_ID, now=NOW)
    assert [row["symbol"] for row in released] == [SYMBOL]
    async with demand_db.session() as session:
        state = await session.get(models.StrategyInstanceUniverse, iid)
        instance = (
            await session.execute(select(models.StrategyInstance).where(models.StrategyInstance.instance_id == iid))
        ).scalar_one()
        assert state is not None
        assert state.exit_only_symbols == [] and state.active_symbols == ["rb"]
        assert state.revision >= 2
        assert instance.subscriptions == [
            {"symbol": "rb", "interval": "15m"},
            {"symbol": "rb", "interval": "1m"},
        ]
        releases = list(
            (
                await session.execute(
                    select(models.StrategyInstanceUniverseRelease).where(
                        models.StrategyInstanceUniverseRelease.instance_id == iid
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(releases) == 1 and releases[0].symbol == SYMBOL
        assert releases[0].removed_effective_day == EFFECTIVE
        assert (
            await session.execute(
                select(func.count())
                .select_from(models.AuditLog)
                .where(models.AuditLog.action == "strategy.universe.released")
            )
        ).scalar_one() == 1

    # strategy demand 移除 i；position（柜台快照+本地其他实例投影）/protective/pending 仍持有 i。
    assert await reader.strategy_contracts(ACCOUNT_ID) == frozenset({"rb2605"})
    snapshot = await CtpDemandCollector(await _reader(_DemandRedis({}))).collect(ACCOUNT_ID)
    # 重新用带柜台快照的 reader 验证 position demand。
    snapshot = await CtpDemandCollector(reader).collect(ACCOUNT_ID)
    assert snapshot is not None
    assert snapshot.strategy == frozenset({"rb2605"})
    assert CONTRACT in snapshot.position  # 柜台/其他策略仓仍在：POSITION demand 自行保有行情
    assert CONTRACT in snapshot.protective
    assert CONTRACT in snapshot.pending_order

    # API：已释放列表反映真实释放（含 released_at / removed_effective_day）。
    data = await universe_instance.get_instance_universe(iid, is_admin=True)
    assert [row["symbol"] for row in data["released"]] == [SYMBOL]
    assert data["exit_only"] == [] and data["subscriptions"] == [
        {"symbol": "rb", "interval": "15m"},
        {"symbol": "rb", "interval": "1m"},
    ]

    # 幂等：重复协调不重复释放/audit/revision。
    revision_before = await _state_revision(demand_db, iid)
    assert await live_state.release_exit_only_symbols(iid, ACCOUNT_ID, now=NOW) == []
    assert (await _state_revision(demand_db, iid)) == revision_before
    async with demand_db.session() as session:
        assert (
            await session.execute(
                select(func.count())
                .select_from(models.StrategyInstanceUniverseRelease)
                .where(models.StrategyInstanceUniverseRelease.instance_id == iid)
            )
        ).scalar_one() == 1
        assert (
            await session.execute(
                select(func.count())
                .select_from(models.AuditLog)
                .where(models.AuditLog.action == "strategy.universe.released")
            )
        ).scalar_one() == 1


async def _state_revision(db: Any, iid: str) -> int:
    async with db.session() as session:
        state = await session.get(models.StrategyInstanceUniverse, iid)
        assert state is not None
        return int(state.revision)
