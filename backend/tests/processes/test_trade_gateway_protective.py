"""trade_gateway 保护单触发、执行与 rearm 用例。

由 ``test_trade_gateway.py`` 按场景拆出；仅移动定义与 import，
测试函数体/断言/parametrize/fixture 语义不变。
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from futures_trading.common.market_data_dto import Tick
from futures_trading.common.order_contract import Direction, Offset, PriceType
from futures_trading.common.risk_severity import RiskSeverity
from futures_trading.common.types import Price, Quantity
from futures_trading.processes import trade_gateway_helpers as tg_helpers
from futures_trading.processes import trade_gateway_protective_execute as tg_execute
from futures_trading.processes import trade_gateway_protective_recovery as tg_recovery
from futures_trading.processes.trade_gateway import GatewaySession, TradeGateway, _AccountRouter
from futures_trading.trading.application.execution import ExecutionResult
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from tests.support.protective import patch_protective_database

from ._outbox_gateway_support import patch_gateway_db, payload_to_command
from ._protective_gateway_support import protective_gateway
from ._trade_gateway_core_support import PAYLOAD, FakeBus, FakeExecutor, _offline_gateway
from ._trade_gateway_protective_support import (
    _FailingProtectiveGateway,
    _fetch_protective_row,
    _fetch_risk_events,
    _protective_session,
    _ProtectiveGateway,
    _ScriptedExecutor,
    _seed_instance_fill,
    _seed_protective,
    _seed_residual_order,
    _SequenceProtectiveGateway,
)


async def test_protective_triggers_when_reconciled_false_and_is_idempotent(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """对账失败时保护单仍触发；重复 tick 不重复平仓；普通开仓仍被拒。"""
    patch_protective_database(monkeypatch, db)
    owner_id, account_id = await _seed_protective(db)
    executor = FakeExecutor(db=db)
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway(),
        executor=executor,
        reconciled=False,  # 对账失败
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    monkeypatch.setattr(
        gateway,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=datetime.now(UTC),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        await gateway._check_protectives({account_id: session})
        await gateway._check_protectives({account_id: session})  # 重复 tick
    finally:
        gateway._quote_redis.close()

    assert len(executor.calls) == 1
    command = executor.calls[0]
    assert command.account_id == account_id
    assert command.quantity == Decimal("2")  # 保护单剩余量
    assert command.direction is Direction.SHORT
    assert command.offset is Offset.CLOSE_TODAY
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
    assert row.status == "FILLED"
    assert row.executed_order_id is not None
    assert row.executed_order_id.startswith("sim-protective-po-w1-09-")

    # 解耦只针对保护单：同一 session 的普通开仓仍被对账门控拒绝
    router = _AccountRouter({account_id: session}, lambda _s, _a=None: asyncio.sleep(0))
    with pytest.raises(RuntimeError, match="对账未通过"):
        await router.execute(
            payload_to_command({**PAYLOAD, "account_id": account_id, "direction": "LONG", "offset": "OPEN"})
        )
    assert len(executor.calls) == 1


async def test_protective_instance_waits_for_resync_then_triggers_when_reconciled_false(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重连同步未完成不得误标 REJECTED；同步完成且对账失败仍须触发。"""
    patch_protective_database(monkeypatch, db)
    patch_gateway_db(monkeypatch, db)
    owner_id, account_id = await _seed_protective(db, instance_id="inst-resync", quantity="2")
    executor = FakeExecutor(db=db)
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway(),
        executor=executor,
        reconciled=False,
        resync_complete=False,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    monkeypatch.setattr(
        gateway,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=datetime.now(UTC),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        await gateway._check_protectives({account_id: session})
        async with db.session() as db_session:
            row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
        assert executor.calls == []
        assert row.status == "ARMED"  # 同步未完成：延后，不得 REJECTED

        # 重连同步完成（本地 trades 已补拉）且对账仍失败 → 保护单必须触发
        await _seed_instance_fill(db, instance_id="inst-resync", quantity="2")
        session.resync_complete = True
        await gateway._check_protectives({account_id: session})
        await gateway._check_protectives({account_id: session})  # 重复 tick
    finally:
        gateway._quote_redis.close()

    assert len(executor.calls) == 1
    assert executor.calls[0].quantity == Decimal("2")
    assert executor.calls[0].direction is Direction.SHORT
    assert executor.calls[0].offset is Offset.CLOSE_TODAY
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
    assert row.status == "FILLED"
    assert row.executed_order_id is not None
    assert row.executed_order_id.startswith("sim-protective-po-w1-09-")


async def test_protective_position_query_failure_delays_instead_of_rejecting(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """柜台持仓查询失败时延后，不得把 ARMED 标成无持仓 REJECTED。"""
    patch_protective_database(monkeypatch, db)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    executor = FakeExecutor()
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_FailingProtectiveGateway(),
        executor=executor,
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    async with protective_gateway(monkeypatch, account_id) as gateway:
        await gateway._check_protectives({account_id: session})
    assert executor.calls == []
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
    assert row.status == "ARMED"
    assert row.error is None


async def test_protective_partial_fill_rearms_remaining_until_fully_closed(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1：保护单部分成交不得标 FILLED；剩余量重新 ARMED 继续保护。"""
    patch_protective_database(monkeypatch, db)
    patch_gateway_db(monkeypatch, db)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    executor = _ScriptedExecutor(["1", "1"], db=db)
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway(),
        executor=executor,
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    async with protective_gateway(monkeypatch, account_id) as gateway:
        await gateway._check_protectives({account_id: session})
        async with db.session() as db_session:
            row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
        assert row.status == "ARMED"
        assert row.quantity == Decimal("1")
        assert "部分成交" in str(row.error)

        await gateway._check_protectives({account_id: session})

    assert len(executor.calls) == 2
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
    assert row.status == "FILLED"
    assert row.executed_order_id is not None
    assert row.executed_order_id.startswith("sim-protective-po-w1-09-")


async def test_protective_mid_chase_guard_block_rearms_actual_remaining(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1：追价中途被 guard 阻断时保留已提交部分成交，按实际剩余量 rearm。"""
    patch_protective_database(monkeypatch, db)
    patch_gateway_db(monkeypatch, db)
    owner_id, account_id = await _seed_protective(db, quantity="2")

    class _BlockedPartialExecutor(_ScriptedExecutor):
        async def execute_attempt(self, command: Any, tick: Any = None, *, attempt_key: str) -> Any:
            del attempt_key
            result = await self.execute(command, tick)
            return replace(
                result,
                blocked_code="TRADE_GUARD_HALT_ALL",
                blocked_message="交易保护：全部报单已暂停（HALT_ALL），仅允许撤单",
            )

    executor = _BlockedPartialExecutor(["1"], db=db)
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway(),
        executor=executor,
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    async with protective_gateway(monkeypatch, account_id) as gateway:
        await gateway._check_protectives({account_id: session})
        async with db.session() as db_session:
            row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
        assert row.status == "ARMED"
        assert row.quantity == Decimal("1")
        assert "部分成交" in str(row.error)

    events = await _fetch_risk_events(db, "PROTECTIVE_TRIGGER_BLOCKED")
    assert len(events) == 1
    assert events[0].severity == RiskSeverity.CRITICAL
    assert events[0].detail["submitted"] == "1"


async def test_protective_plan_failure_keeps_remaining_armed_and_records_error(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1：分批计划中途失败要分别记录；已成交部分不能让剩余仓位裸奔。"""
    patch_protective_database(monkeypatch, db)
    patch_gateway_db(monkeypatch, db)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    executor = _ScriptedExecutor(["1", RuntimeError("平昨柜台拒单")], db=db)
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway(today=1, yesterday=1, total=2),
        executor=executor,
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    async with protective_gateway(monkeypatch, account_id) as gateway:
        await gateway._check_protectives({account_id: session})

    assert [call[0].offset for call in executor.calls] == [
        Offset.CLOSE_TODAY,
        Offset.CLOSE_YESTERDAY,
    ]
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
    assert row.status == "ARMED"
    assert row.quantity == Decimal("1")
    assert "CLOSE_YESTERDAY" in str(row.error)
    assert "平昨柜台拒单" in str(row.error)


async def test_protective_execution_receives_trigger_tick(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """P1：触发时的 tick 必须传给执行器（MARKET→LIMIT 追价，不发裸市价）。"""
    patch_protective_database(monkeypatch, db)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    executor = _ScriptedExecutor(["2"], db=db)
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway(),
        executor=executor,
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    async with protective_gateway(monkeypatch, account_id) as gateway:
        await gateway._check_protectives({account_id: session})
    assert len(executor.calls) == 1
    command, tick = executor.calls[0]
    assert command.price_type is PriceType.MARKET
    assert tick is not None
    assert tick.last_price == Decimal("2990")


async def test_protective_stale_tick_defers_without_submitting(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """P1：行情快照过期时不得发单（继续 ARMED），避免裸 MARKET 被拒。"""
    patch_protective_database(monkeypatch, db)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    executor = _ScriptedExecutor(["2"])
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway(),
        executor=executor,
        reconciled=False,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    stale_ts = datetime.now(UTC) - timedelta(seconds=tg_helpers.PROTECTIVE_TICK_MAX_AGE_SECONDS + 10)
    monkeypatch.setattr(
        gateway,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=stale_ts,
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        await gateway._check_protectives({account_id: session})
    finally:
        gateway._quote_redis.close()
    assert executor.calls == []
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
    assert row.status == "ARMED"


def test_order_submit_record_persists_protective_params(monkeypatch: pytest.MonkeyPatch) -> None:
    """P0：提交投影必须携带保护单参数（供 order 表落库）。"""
    gateway = _offline_gateway(FakeBus(), monkeypatch)
    records: list[dict[str, Any]] = []
    gateway._record_sink = records.append
    command = payload_to_command(
        {
            **PAYLOAD,
            "account_id": 7,
            "stop_loss_price": "2950",
            "take_profit_price": "3150",
            "trailing_mode": "TICKS",
            "trail_distance": "5",
        }
    )
    gateway.submit(command)
    assert len(records) == 1
    assert Decimal(records[0]["stop_loss_price"]) == Decimal("2950")
    assert Decimal(records[0]["take_profit_price"]) == Decimal("3150")
    assert records[0]["trailing_mode"] == "TICKS"
    assert Decimal(records[0]["trail_distance"]) == Decimal("5")


# ---- 复审修复项：P0 / P1 / P2 ----


def test_tick_stale_uses_local_time_for_naive_beijing_tick() -> None:
    """生产 tick 是 naive 北京时间，不得按 UTC 比较（固定差 8 小时）。"""
    gateway = TradeGateway([], dry_run=True)

    def tick(ts: datetime) -> Tick:
        return Tick(
            symbol="rb",
            ts=ts,
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        )

    try:
        # 当前 naive 北京时间：不过期
        assert gateway._tick_stale(tick(datetime.now())) is False
        # 5 分钟前 naive 北京时间：过期
        assert gateway._tick_stale(tick(datetime.now() - timedelta(minutes=5))) is True
        # aware UTC 仍按真实时刻正确判断
        assert gateway._tick_stale(tick(datetime.now(UTC))) is False
        assert gateway._tick_stale(tick(datetime.now(UTC) - timedelta(minutes=5))) is True
    finally:
        gateway._quote_redis.close()


async def test_protective_unconfirmed_zero_fill_rearms_and_records_risk_event(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """撤单未确认/零成交不得直接 REJECTED；保留 ARMED 并写风险事件。"""
    patch_gateway_db(monkeypatch, db)
    patch_protective_database(monkeypatch, db)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    executor = _ScriptedExecutor(
        [RuntimeError("撤单未确认")],
    )
    session = _protective_session(account_id, owner_id, executor)
    async with protective_gateway(monkeypatch, account_id) as gateway:
        await gateway._check_protectives({account_id: session})

    row = await _fetch_protective_row(db)
    events = await _fetch_risk_events(db, "PROTECTIVE_ORDER_UNCONFIRMED")
    assert row.status == "ARMED"
    assert row.quantity == Decimal("2")
    assert "继续保护" in str(row.error)
    assert len(events) == 1


async def test_protective_zero_fill_incomplete_rearms_instead_of_rejecting(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """撤单未确认/未成交（completed=False、filled=0）不得直接 REJECTED。"""
    patch_gateway_db(monkeypatch, db)
    patch_protective_database(monkeypatch, db)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    executor = _ScriptedExecutor(
        [
            ExecutionResult(
                requested=Quantity(Decimal("2")),
                filled=Quantity(Decimal("0")),
                remaining=Quantity(Decimal("2")),
                attempts=1,
                avg_price=None,
                completed=False,  # 撤单未确认/未成交
            )
        ]
    )
    session = _protective_session(account_id, owner_id, executor)
    async with protective_gateway(monkeypatch, account_id) as gateway:
        await gateway._check_protectives({account_id: session})

    row = await _fetch_protective_row(db)
    events = await _fetch_risk_events(db, "PROTECTIVE_ORDER_UNCONFIRMED")
    assert row.status == "ARMED"
    assert row.quantity == Decimal("2")
    assert "继续保护" in str(row.error)
    assert len(events) == 1


async def test_protective_explicit_counter_rejection_marks_rejected(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """只有柜台明确拒单（rejected=True 且零成交）才置 REJECTED。"""
    patch_gateway_db(monkeypatch, db)
    patch_protective_database(monkeypatch, db)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    executor = _ScriptedExecutor(
        [
            ExecutionResult(
                requested=Quantity(Decimal("2")),
                filled=Quantity(Decimal("0")),
                remaining=Quantity(Decimal("2")),
                attempts=1,
                avg_price=None,
                completed=False,
                rejected=True,
            )
        ]
    )
    session = _protective_session(account_id, owner_id, executor)
    async with protective_gateway(monkeypatch, account_id) as gateway:
        await gateway._check_protectives({account_id: session})

    row = await _fetch_protective_row(db)
    events = await _fetch_risk_events(db, "PROTECTIVE_ORDER_REJECTED")
    assert row.status == "REJECTED"
    assert len(events) == 1


async def test_protective_execution_uses_own_fill_when_other_batch_closes(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """其它订单同时平仓放大持仓差，不得把本单误判为全部成交。"""
    patch_protective_database(monkeypatch, db)
    patch_gateway_db(monkeypatch, db)
    monkeypatch.setattr(tg_recovery, "PROTECTIVE_FILL_PROJECTION_WAIT_SECONDS", 0.05)
    owner_id, account_id = await _seed_protective(db, quantity="3")
    # 执行前总持仓 5（本单 3 + 其它订单 2）；执行期间本单成交 1 手、
    # 其它订单平掉 2 手 → 持仓差为 3，旧逻辑会把本单误算成 3 手全平。
    executor = _ScriptedExecutor(["1"], db=db)
    session = _protective_session(account_id, owner_id, executor, gateway=_SequenceProtectiveGateway(["5", "2"]))
    async with protective_gateway(monkeypatch, account_id) as gateway:
        await gateway._check_protectives({account_id: session})

    assert len(executor.calls) == 1
    row = await _fetch_protective_row(db)
    assert row.status == "ARMED"
    # 本单成交 1 手 → 剩余 2 手，再与当前总持仓 2 手取小。
    assert row.quantity == Decimal("2")


async def test_protective_execution_uses_own_fill_when_other_batch_opens(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """其它订单同时开仓掩盖持仓差，本单剩余量仍按本单成交计算。"""
    patch_protective_database(monkeypatch, db)
    patch_gateway_db(monkeypatch, db)
    monkeypatch.setattr(tg_recovery, "PROTECTIVE_FILL_PROJECTION_WAIT_SECONDS", 0.05)
    owner_id, account_id = await _seed_protective(db, quantity="3")
    # 执行前总持仓 3；本单成交 1、其它订单新开 3 → 执行后总持仓 5。
    executor = _ScriptedExecutor(["1"], db=db)
    session = _protective_session(account_id, owner_id, executor, gateway=_SequenceProtectiveGateway(["3", "5"]))
    async with protective_gateway(monkeypatch, account_id) as gateway:
        await gateway._check_protectives({account_id: session})

    row = await _fetch_protective_row(db)
    assert row.status == "ARMED"
    assert row.quantity == Decimal("2")


async def test_protective_execution_holds_executing_when_fill_projection_incomplete(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """执行器报成交但成交投影未落库时，不得按持仓差补量或 rearm。"""
    patch_protective_database(monkeypatch, db)
    patch_gateway_db(monkeypatch, db)
    monkeypatch.setattr(tg_recovery, "PROTECTIVE_FILL_PROJECTION_WAIT_SECONDS", 0.05)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    # 执行器报 2 手成交，但没有任何成交投影落库；持仓从 2 → 0。
    executor = _ScriptedExecutor(["2"])
    session = _protective_session(account_id, owner_id, executor, gateway=_SequenceProtectiveGateway(["2", "0"]))
    async with protective_gateway(monkeypatch, account_id) as gateway:
        await gateway._check_protectives({account_id: session})

    row = await _fetch_protective_row(db)
    events = await _fetch_risk_events(db, "PROTECTIVE_ORDER_UNVERIFIED")
    assert row.status == "EXECUTING"
    assert row.quantity == Decimal("2")
    assert len(events) == 1
    assert events[0].severity == RiskSeverity.CRITICAL


async def test_protective_rearm_blocked_when_residual_order_cancel_unconfirmed(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """撤单未确认 + 残留活动订单时保持 EXECUTING，不重复平仓。"""
    patch_protective_database(monkeypatch, db)
    patch_gateway_db(monkeypatch, db)
    monkeypatch.setattr(tg_recovery, "PROTECTIVE_FILL_PROJECTION_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(tg_recovery, "PROTECTIVE_CANCEL_CONFIRM_SECONDS", 0.1)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    await _seed_residual_order(db, account_id=account_id, protective_id="po-w1-09", status="SUBMITTED")
    # 本单成交 1 手；撤单接口调用成功但订单一直显示 SUBMITTED（未确认）。
    executor = _ScriptedExecutor(["1"], db=db, query_status="SUBMITTED")
    session = _protective_session(account_id, owner_id, executor)
    async with protective_gateway(monkeypatch, account_id) as gateway:
        await gateway._check_protectives({account_id: session})
        calls_after_first = len(executor.calls)
        await gateway._check_protectives({account_id: session})

    assert len(executor.cancelled) == 1
    assert calls_after_first == 1
    assert len(executor.calls) == 1  # 第二次 tick 不得重复平仓
    row = await _fetch_protective_row(db)
    events = await _fetch_risk_events(db, "PROTECTIVE_REARM_BLOCKED")
    assert row.status == "EXECUTING"
    assert len(events) == 1
    assert events[0].severity == RiskSeverity.CRITICAL


async def test_protective_rearm_cooldown_prevents_per_second_retry(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """零成交 rearm 后有冷却，下一 tick 不会每秒重复发单。"""
    patch_protective_database(monkeypatch, db)
    patch_gateway_db(monkeypatch, db)
    monkeypatch.setattr(tg_recovery, "PROTECTIVE_REARM_COOLDOWN_SECONDS", 30.0)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    executor = _ScriptedExecutor(
        [
            ExecutionResult(
                requested=Quantity(Decimal("2")),
                filled=Quantity(Decimal("0")),
                remaining=Quantity(Decimal("2")),
                attempts=1,
                avg_price=None,
                completed=False,
            )
        ]
    )
    session = _protective_session(account_id, owner_id, executor)
    async with protective_gateway(monkeypatch, account_id, now=datetime.now) as gateway:
        await gateway._check_protectives({account_id: session})
        await gateway._check_protectives({account_id: session})

    assert len(executor.calls) == 1
    row = await _fetch_protective_row(db)
    assert row.status == "ARMED"
    assert row.quantity == Decimal("2")


async def test_protective_rearm_exhausted_keeps_executing_and_writes_p0(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """连续零成交达到最大重试后保持 EXECUTING + P0，不再自动 rearm。"""
    patch_protective_database(monkeypatch, db)
    patch_gateway_db(monkeypatch, db)
    monkeypatch.setattr(tg_recovery, "PROTECTIVE_REARM_COOLDOWN_SECONDS", 0.0)
    monkeypatch.setattr(tg_execute, "PROTECTIVE_REARM_MAX_ATTEMPTS", 2)
    owner_id, account_id = await _seed_protective(db, quantity="2")
    zero = ExecutionResult(
        requested=Quantity(Decimal("2")),
        filled=Quantity(Decimal("0")),
        remaining=Quantity(Decimal("2")),
        attempts=1,
        avg_price=None,
        completed=False,
    )
    executor = _ScriptedExecutor([zero, zero, zero])
    session = _protective_session(account_id, owner_id, executor)
    async with protective_gateway(monkeypatch, account_id, now=datetime.now) as gateway:
        await gateway._check_protectives({account_id: session})
        await gateway._check_protectives({account_id: session})
        await gateway._check_protectives({account_id: session})
        await gateway._check_protectives({account_id: session})

    assert len(executor.calls) == 3
    row = await _fetch_protective_row(db)
    events = await _fetch_risk_events(db, "PROTECTIVE_REARM_EXHAUSTED")
    assert row.status == "EXECUTING"
    assert len(events) == 1
    assert events[0].severity == RiskSeverity.CRITICAL
