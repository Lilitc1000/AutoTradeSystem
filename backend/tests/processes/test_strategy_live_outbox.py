"""策略单在同一 ``_flush_live`` 事务内写 ``order_outbox``（真实 PG）。

覆盖 docs/agents/order-outbox-design.md §22 与硬切：
- 策略单永远走 outbox：intent + ownership 预占 + outbox 同事务，提交后不 direct publish；
- 被 ``persist_intents`` 跳过（活动冲突）/ ownership 冲突的 intent 不写 outbox；
- 多腿：``batch_id`` 由 intent_key 派生，``leg_no/leg_count`` 按 payload 顺序；
- 重复 intent 幂等：既有 outbox 行（含终态）不复活；
- outbox 入队失败：事务整体回滚，intent/ownership/outbox 均无新增、无 publish。

时间口径：outbox ``expires_at`` 为 aware UTC（now+TTL），与运行时 naive 本地
时间分开，禁止 +8。
"""

from __future__ import annotations

import contextlib
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from uuid import NAMESPACE_URL, uuid5

import pytest
from sqlalchemy import select, update

from futures_trading.common.risk_severity import RiskSeverity
from futures_trading.common.settings import settings
from futures_trading.processes import strategy_core
from futures_trading.processes import strategy_core_orders as core_orders
from futures_trading.processes import strategy_core_state as core_state
from futures_trading.processes.strategy_core_types import LiveRuntime
from futures_trading.trading.application.execution.broker_position_snapshot import (
    BrokerPositionSnapshot,
)
from futures_trading.trading.application.execution.order_outbox import enqueue as enqueue_outbox
from futures_trading.trading.application.execution.order_outbox import enqueue_cancel
from futures_trading.trading.application.execution.projections import DerivedPosition
from futures_trading.trading.application.strategy.intent import (
    cancel_intents_for_instance_in_session,
)
from futures_trading.trading.application.strategy.live import strategy_live_flush as strategy_live_flush
from futures_trading.trading.application.strategy.live.strategy_live_recovery import (
    recover_instance_intents,
)
from futures_trading.trading.application.strategy.live.strategy_live_runtime import (
    LiveIntent,
    LiveRuntimeSnapshot,
)
from futures_trading.trading.application.strategy.live.strategy_live_service import LiveInstance
from futures_trading.trading.application.strategy.live.strategy_live_store import (
    OWNERSHIP_CONFLICT_REASON,
    persist_intents,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    Order,
    OrderOutbox,
    RiskEvent,
    Strategy,
    StrategyInstance,
    StrategyOrderIntent,
    StrategyPositionOwnership,
    TradeAccount,
    WebUser,
)

pytestmark = pytest.mark.db


class _DbRuntime:
    """``_flush_live`` 所需的最小运行时：drain/attach/cancel + snapshot。"""

    def __init__(self, instance_id: str, intents: list[LiveIntent]) -> None:
        self.instance_id = instance_id
        self._intents = {intent.intent_key: intent for intent in intents}
        self._dirty = set(self._intents)
        self._order_ids: dict[str, list[str]] = {}
        self.attached: list[tuple[str, str]] = []
        self.cancelled: list[tuple[str, str]] = []
        self.last_event_seq = 1

    @property
    def intents(self) -> tuple[LiveIntent, ...]:
        return tuple(self._intents.values())

    def drain_events(self) -> list[object]:
        return []

    def drain_intents(self) -> list[LiveIntent]:
        keys = sorted(self._dirty)
        self._dirty.clear()
        return [self._intents[key] for key in keys]

    def export_snapshot(self) -> LiveRuntimeSnapshot:
        return LiveRuntimeSnapshot(
            instance_id=self.instance_id,
            kind="IR",
            last_event_seq=self.last_event_seq,
            watermark=None,
            states=(),
            decided=(),
            ownership=(),
        )

    def attach_order(self, intent_key: str, order_id: str, *, ts: datetime) -> None:
        del ts
        self.attached.append((intent_key, order_id))
        keys = self._order_ids.setdefault(intent_key, [])
        keys.append(order_id)
        self._intents[intent_key] = replace(self._intents[intent_key], order_ids=",".join(keys))
        self._dirty.add(intent_key)

    def cancel_execution(self, intent_key: str, reason: str, *, ts: datetime) -> None:
        del ts
        self.cancelled.append((intent_key, reason))
        self._intents[intent_key] = replace(
            self._intents[intent_key],
            status="CANCELLED",
            cancel_reason=reason,
        )
        self._dirty.add(intent_key)


def _intent(
    *,
    instance_id: str,
    account_id: int,
    action: str = "OPEN",
    direction: str = "LONG",
    symbol: str = "rb",
    contract: str = "rb2510",
    quantity: str = "1",
    status: str = "EXECUTING",
    key: str = "key-open-1",
    intent_id: str = "intent-open-1",
) -> LiveIntent:
    return LiveIntent(
        intent_id=intent_id,
        intent_key=key,
        instance_id=instance_id,
        account_id=account_id,
        rule_id="s1",
        symbol=symbol,
        contract=contract,
        action=action,
        direction=direction,
        quantity=Decimal(quantity),
        quantity_mode="RISK" if action == "OPEN" else "ALL",
        requested_lots=None,
        signal_bar_close_ts=datetime(2026, 1, 5, 9, 0),
        signal_bar_close=Decimal("3500"),
        signal_timeframe="15m",
        execution_timeframe="1m",
        execution_open_ts=datetime(2026, 1, 5, 9, 16),
        status=status,
    )


@pytest.fixture
async def seeded_db(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> tuple[Database, int, str, list[tuple[str, str, dict[str, object]]]]:
    """真实 PG + 账号/策略/实例；策略发单不触 Redis（当前态写为 no-op）。"""
    monkeypatch.setattr(core_state, "database", db)
    monkeypatch.setattr(strategy_live_flush, "database", db)
    audited: list[tuple[str, str, dict[str, object]]] = []

    async def fake_audit(action: str, actor: str, detail: dict[str, object]) -> None:
        audited.append((action, actor, detail))

    async def fake_risk(*_args: object, **_kwargs: object) -> None:
        return None

    async def noop(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(strategy_live_flush, "record_audit", fake_audit)
    monkeypatch.setattr(core_orders, "record_risk_event", fake_risk)
    monkeypatch.setattr(strategy_live_flush, "heartbeat", noop)
    monkeypatch.setattr(strategy_live_flush, "write_live_runtime_state", noop)

    suffix = uuid.uuid4().hex[:8]
    instance_id = f"si-outbox-{suffix}"
    async with db.session() as session:
        user = WebUser(
            username=f"o2a-{suffix}",
            password_hash="x",
            role="admin",
        )
        session.add(user)
        await session.flush()
        account = TradeAccount(
            owner_id=user.id,
            name=f"o2a-{suffix}",
            broker_id="9999",
            environment="SIM",
            user_id=f"ctp-{suffix}",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://md",
            trade_front="tcp://td",
            is_active=True,
        )
        session.add(account)
        await session.flush()
        strategy = Strategy(
            strategy_id=f"stg-{suffix}",
            name=f"stg-{suffix}",
            owner_id=user.id,
            type="USER",
            universe=["rb"],
            status="READY",
        )
        session.add(strategy)
        await session.flush()
        session.add(
            StrategyInstance(
                instance_id=instance_id,
                owner_id=user.id,
                strategy_pk=strategy.id,
                param_version=1,
                mode="SIM",
                account_id=account.id,
                execution_environment="SIM",
                status="RUNNING",
                subscriptions=[{"symbol": "rb", "interval": "1m"}],
                state={},
                capital_slice=Decimal("1000000"),
                slice_peak=Decimal("1000000"),
                daily_pnl=Decimal("0"),
            )
        )
        account_id = int(account.id)
    return db, account_id, instance_id, audited


def _live(instance_id: str, account_id: int) -> LiveInstance:
    return cast(LiveInstance, SimpleNamespace(instance_id=instance_id, account_id=account_id))


async def _outbox_rows(db: Database) -> list[OrderOutbox]:
    async with db.session() as session:
        return list((await session.execute(select(OrderOutbox).order_by(OrderOutbox.id))).scalars().all())


async def _intent_rows(db: Database) -> list[StrategyOrderIntent]:
    async with db.session() as session:
        return list((await session.execute(select(StrategyOrderIntent))).scalars().all())


async def _ownership_rows(db: Database) -> list[StrategyPositionOwnership]:
    async with db.session() as session:
        return list((await session.execute(select(StrategyPositionOwnership))).scalars().all())


def _assert_near_utc_now(value: datetime | None, *, tolerance_seconds: float = 1.0) -> None:
    """timestamptz 写入口径断言：必须接近真实 UTC，漂移 +8h 即失败（C5）。"""
    assert value is not None
    aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    assert abs((datetime.now(UTC) - aware).total_seconds()) < tolerance_seconds


async def _run_publish(
    *,
    instance_id: str,
    account_id: int,
    intent: LiveIntent,
) -> _DbRuntime:
    runtime = _DbRuntime(instance_id, [intent])
    supervisor = strategy_core.StrategySupervisor()
    await supervisor._publish_live_intents(
        cast(LiveRuntime, runtime),
        _live(instance_id, account_id),
        (intent,),
        Decimal("3500"),
    )
    return runtime


async def test_strategy_intent_ownership_outbox_commit_in_one_transaction(
    seeded_db: tuple[Database, int, str, list[tuple[str, str, dict[str, object]]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正向：intent/ownership/outbox 同事务提交，提交后不 direct publish。"""
    db, account_id, instance_id, _audited = seeded_db
    monkeypatch.setattr(settings, "outbox_strategy_ttl_seconds", 60)
    intent = _intent(instance_id=instance_id, account_id=account_id)

    runtime = await _run_publish(instance_id=instance_id, account_id=account_id, intent=intent)

    rows = await _outbox_rows(db)
    assert len(rows) == 1
    row = rows[0]
    assert row.source == "STRATEGY"
    assert row.status == "PENDING"
    assert row.account_id == account_id
    assert row.instance_id == instance_id
    assert row.signal_id == intent.intent_id
    assert row.contract == "rb2510"
    assert row.symbol == "rb"
    assert row.direction == "LONG"
    assert row.offset == "OPEN"
    assert row.quantity == Decimal("1")
    assert row.batch_id is None
    assert row.leg_no == 0
    assert row.leg_count == 1
    assert row.order_id == f"{instance_id}-{row.idempotency_key}"
    assert row.payload["outbox_id"] == row.outbox_id
    assert row.payload["idempotency_key"] == row.idempotency_key
    assert row.payload["account_id"] == account_id
    assert row.payload["source"] == "STRATEGY"
    assert row.payload["leg_count"] == 1
    assert row.payload["expires_at"] == row.expires_at.isoformat()

    remaining = (row.expires_at - datetime.now(UTC)).total_seconds()
    assert 55 <= remaining <= 65

    intents = await _intent_rows(db)
    assert len(intents) == 1
    assert intents[0].status == "EXECUTING"
    assert intents[0].order_ids == row.order_id
    assert runtime.attached == [(intent.intent_key, row.order_id)]

    ownership = await _ownership_rows(db)
    assert len(ownership) == 1
    assert ownership[0].account_id == account_id
    assert ownership[0].symbol == "rb"
    assert Decimal(ownership[0].reserved_qty or 0) == Decimal("1")


async def test_flush_opens_single_db_transaction(
    seeded_db: tuple[Database, int, str, list[tuple[str, str, dict[str, object]]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """一次策略 flush 只开一个 DB 事务（ownership/intent/outbox 同事务）。"""
    db, account_id, instance_id, _audited = seeded_db
    opens = 0

    class _CountingDatabase:
        def __init__(self, inner: Database) -> None:
            self._inner = inner

        @contextlib.asynccontextmanager
        async def session(self):
            nonlocal opens
            opens += 1
            async with self._inner.session() as session:
                yield session

    monkeypatch.setattr(strategy_live_flush, "database", _CountingDatabase(db))
    intent = _intent(instance_id=instance_id, account_id=account_id)

    await _run_publish(instance_id=instance_id, account_id=account_id, intent=intent)

    assert opens == 1
    assert len(await _outbox_rows(db)) == 1
    assert len(await _intent_rows(db)) == 1
    assert len(await _ownership_rows(db)) == 1


async def test_skipped_intent_writes_no_outbox_and_is_cancelled(
    seeded_db: tuple[Database, int, str, list[tuple[str, str, dict[str, object]]]],
) -> None:
    """活动唯一索引冲突（skipped）不得写 outbox，runtime 仍取消该 intent。"""
    db, account_id, instance_id, audited = seeded_db
    other = _intent(
        instance_id=instance_id,
        account_id=account_id,
        key="key-other",
        intent_id="intent-other",
    )
    async with db.session() as session:
        await persist_intents(session, [other])
    pending = _intent(instance_id=instance_id, account_id=account_id)

    runtime = await _run_publish(instance_id=instance_id, account_id=account_id, intent=pending)

    assert await _outbox_rows(db) == []
    assert runtime.cancelled == [(pending.intent_key, core_orders.ACTIVE_INTENT_CONFLICT)]
    rows = await _intent_rows(db)
    assert {row.intent_key for row in rows} == {"key-other"}
    assert any(action == "strategy.live_intent_conflict_skipped" for action, _a, _d in audited)


async def test_pre_skipped_intent_writes_no_outbox_and_is_cancelled(
    seeded_db: tuple[Database, int, str, list[tuple[str, str, dict[str, object]]]],
) -> None:
    """第一次 flush 已判定的 skipped intent：不 attach、不写 outbox、不 publish。"""
    db, account_id, instance_id, _audited = seeded_db
    intent = _intent(instance_id=instance_id, account_id=account_id)
    runtime = _DbRuntime(instance_id, [intent])
    supervisor = strategy_core.StrategySupervisor()

    await supervisor._publish_live_intents(
        cast(LiveRuntime, runtime),
        _live(instance_id, account_id),
        (intent,),
        Decimal("3500"),
        skipped={intent.intent_key},
    )

    assert await _outbox_rows(db) == []
    assert runtime.attached == []
    assert runtime.cancelled == [(intent.intent_key, core_orders.ACTIVE_INTENT_CONFLICT)]


async def test_ownership_conflict_writes_no_outbox_and_cancels_intent(
    seeded_db: tuple[Database, int, str, list[tuple[str, str, dict[str, object]]]],
) -> None:
    """ownership 冲突：intent 同事务取消，outbox 0 行、无报单。"""
    db, account_id, instance_id, audited = seeded_db
    intent = _intent(instance_id=instance_id, account_id=account_id)
    async with db.session() as session:
        await persist_intents(session, [intent])
        session.add(
            StrategyPositionOwnership(
                instance_id="si-other",
                account_id=account_id,
                symbol="rb",
                contract="rb2510",
                direction="LONG",
                rule_id="s1",
                opened_qty=Decimal("1"),
                remaining_qty=Decimal("1"),
                reserved_qty=Decimal("0"),
                acquired_at=datetime.now(UTC),
            )
        )

    runtime = await _run_publish(instance_id=instance_id, account_id=account_id, intent=intent)

    assert await _outbox_rows(db) == []
    assert runtime.cancelled == [(intent.intent_key, OWNERSHIP_CONFLICT_REASON)]
    rows = await _intent_rows(db)
    assert len(rows) == 1
    assert rows[0].status == "CANCELLED"
    assert rows[0].cancel_reason == OWNERSHIP_CONFLICT_REASON
    assert any(action == "strategy.ownership_conflict_skipped" for action, _a, _d in audited)


async def test_shfe_close_multileg_shares_batch_id_and_leg_metadata(
    seeded_db: tuple[Database, int, str, list[tuple[str, str, dict[str, object]]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SHFE 平仓拆两腿：同 batch_id、leg_no {0,1}、leg_count=2、键不同。"""
    db, account_id, instance_id, _audited = seeded_db
    monkeypatch.setattr(core_orders, "is_shfe_like_contract", lambda *_a: True)

    position = DerivedPosition(
        instance_id="broker",
        contract="rb2510",
        symbol="rb",
        direction="LONG",
        quantity=Decimal("2"),
        today_quantity=Decimal("1"),
        yesterday_quantity=Decimal("1"),
        avg_price=None,
    )

    async def fake_snapshot(_account_id: int | None) -> BrokerPositionSnapshot:
        return BrokerPositionSnapshot([position], "ok")

    monkeypatch.setattr(core_orders, "read_broker_positions", fake_snapshot)
    intent = _intent(
        instance_id=instance_id,
        account_id=account_id,
        action="CLOSE",
        direction="LONG",
        quantity="2",
        key="key-close-1",
        intent_id="intent-close-1",
    )

    runtime = await _run_publish(instance_id=instance_id, account_id=account_id, intent=intent)

    rows = await _outbox_rows(db)
    assert len(rows) == 2
    assert {row.offset for row in rows} == {"CLOSE_YESTERDAY", "CLOSE_TODAY"}
    expected_batch = str(uuid5(NAMESPACE_URL, intent.intent_key))
    assert {row.batch_id for row in rows} == {expected_batch}
    assert {row.leg_no for row in rows} == {0, 1}
    assert {row.leg_count for row in rows} == {2}
    assert len({row.idempotency_key for row in rows}) == 2
    assert [row.quantity for row in rows] == [Decimal("1"), Decimal("1")]
    assert len(runtime.attached) == 2
    assert len({order_id for _key, order_id in runtime.attached}) == 2
    assert await _ownership_rows(db) == []


async def test_duplicate_intent_keeps_existing_outbox_terminal_row(
    seeded_db: tuple[Database, int, str, list[tuple[str, str, dict[str, object]]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重复 intent：enqueue 幂等返回既有行，终态不复活、不加行。"""
    db, account_id, instance_id, _audited = seeded_db

    fixed = {
        "instance_id": instance_id,
        "contract": "rb2510",
        "symbol": "rb",
        "direction": "LONG",
        "offset": "OPEN",
        "quantity": "1",
        "price_type": "LIMIT",
        "limit_price": "3500",
        "signal_id": "intent-open-1",
        "idempotency_key": "fixed-idem-key",
        "account_id": account_id,
        "stop_loss_price": None,
        "take_profit_price": None,
        "trailing_mode": "NONE",
        "trail_distance": None,
        "round_id": None,
    }

    def fixed_payload(*_args: object, **_kwargs: object) -> dict[str, object]:
        return dict(fixed)

    monkeypatch.setattr(core_orders, "build_order_payload", fixed_payload)
    intent = _intent(instance_id=instance_id, account_id=account_id)

    await _run_publish(instance_id=instance_id, account_id=account_id, intent=intent)
    rows = await _outbox_rows(db)
    assert len(rows) == 1
    first_expiry = rows[0].expires_at
    async with db.session() as session:
        row = (
            await session.execute(select(OrderOutbox).where(OrderOutbox.idempotency_key == "fixed-idem-key"))
        ).scalar_one()
        row.status = "REJECTED"
        row.result_code = "TEST_TERMINAL"
        row.terminal_at = datetime.now(UTC)

    await _run_publish(instance_id=instance_id, account_id=account_id, intent=intent)

    rows = await _outbox_rows(db)
    assert len(rows) == 1
    assert rows[0].status == "REJECTED"
    assert rows[0].expires_at == first_expiry
    assert rows[0].result_code == "TEST_TERMINAL"


async def test_outbox_enqueue_failure_rolls_back_everything(
    seeded_db: tuple[Database, int, str, list[tuple[str, str, dict[str, object]]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """outbox 入队失败 → 全回滚，intent/ownership/outbox 均无新增、无 publish。"""
    db, account_id, instance_id, _audited = seeded_db

    async def fail(**_kwargs: Any) -> None:
        raise RuntimeError("outbox insert failed")

    monkeypatch.setattr(strategy_live_flush, "enqueue_order_outbox", fail)
    intent = _intent(instance_id=instance_id, account_id=account_id)
    runtime = _DbRuntime(instance_id, [intent])
    supervisor = strategy_core.StrategySupervisor()

    with pytest.raises(RuntimeError, match="outbox insert failed"):
        await supervisor._publish_live_intents(
            cast(LiveRuntime, runtime),
            _live(instance_id, account_id),
            (intent,),
            Decimal("3500"),
        )

    assert await _outbox_rows(db) == []
    assert await _intent_rows(db) == []
    assert await _ownership_rows(db) == []


# --- TTL 校验 / 预检证据 / 终态回灌 / 停止重启收敛 ---


@pytest.mark.parametrize("ttl", [0, -1])
async def test_non_positive_strategy_ttl_rejects_before_enqueue(
    seeded_db: tuple[Database, int, str, list[tuple[str, str, dict[str, object]]]],
    monkeypatch: pytest.MonkeyPatch,
    ttl: int,
) -> None:
    """TTL<=0：事务前拒绝，不写 intent/ownership/outbox，不 publish。"""
    db, account_id, instance_id, _audited = seeded_db
    monkeypatch.setattr(settings, "outbox_strategy_ttl_seconds", ttl)
    intent = _intent(instance_id=instance_id, account_id=account_id)
    runtime = _DbRuntime(instance_id, [intent])
    supervisor = strategy_core.StrategySupervisor()

    with pytest.raises(ValueError, match="OUTBOX_STRATEGY_TTL_SECONDS"):
        await supervisor._publish_live_intents(
            cast(LiveRuntime, runtime),
            _live(instance_id, account_id),
            (intent,),
            Decimal("3500"),
        )

    assert await _outbox_rows(db) == []
    assert await _intent_rows(db) == []
    assert await _ownership_rows(db) == []


async def test_ownership_precheck_db_error_writes_transaction_evidence(
    seeded_db: tuple[Database, int, str, list[tuple[str, str, dict[str, object]]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预检 DB 异常 → 同事务写 audit+P1（reason=PRECHECK_FAILED），不报单。"""
    db, account_id, instance_id, _audited = seeded_db

    async def boom(*_args: object, **_kwargs: object) -> set[str]:
        raise RuntimeError("precheck db down")

    monkeypatch.setattr(strategy_live_flush, "reserve_open_ownership", boom)
    intent = _intent(instance_id=instance_id, account_id=account_id)

    runtime = await _run_publish(instance_id=instance_id, account_id=account_id, intent=intent)

    assert await _outbox_rows(db) == []
    assert runtime.cancelled == [(intent.intent_key, OWNERSHIP_CONFLICT_REASON)]
    rows = await _intent_rows(db)
    assert len(rows) == 1
    assert rows[0].status == "CANCELLED"
    assert rows[0].cancel_reason == OWNERSHIP_CONFLICT_REASON
    async with db.session() as session:
        audits = list(
            (await session.execute(select(AuditLog).where(AuditLog.action == "strategy.ownership_precheck_failed")))
            .scalars()
            .all()
        )
        risks = list(
            (await session.execute(select(RiskEvent).where(RiskEvent.rule == "OWNERSHIP_PRECHECK_FAILED")))
            .scalars()
            .all()
        )
    assert len(audits) == 1
    assert audits[0].detail["reason"] == "PRECHECK_FAILED"
    assert audits[0].detail["published"] is False
    assert len(risks) == 1
    assert risks[0].severity == RiskSeverity.HIGH


async def _expire_outbox(db: Database, outbox_id: str, *, status: str, result_code: str) -> None:
    async with db.session() as session:
        await session.execute(
            update(OrderOutbox)
            .where(OrderOutbox.outbox_id == outbox_id)
            .values(
                status=status,
                result_code=result_code,
                terminal_at=datetime.now(UTC),
            )
        )


async def test_terminal_outbox_converges_intent_and_releases_ownership(
    seeded_db: tuple[Database, int, str, list[tuple[str, str, dict[str, object]]]],
) -> None:
    """outbox EXPIRED 且无订单：intent CANCELLED/OUTBOX_NOT_DELIVERED + 释放占位。"""
    db, account_id, instance_id, _audited = seeded_db
    intent = _intent(instance_id=instance_id, account_id=account_id)
    runtime = await _run_publish(instance_id=instance_id, account_id=account_id, intent=intent)
    rows = await _outbox_rows(db)
    assert len(rows) == 1
    await _expire_outbox(db, rows[0].outbox_id, status="EXPIRED", result_code="ORDER_EXPIRED")

    supervisor = strategy_core.StrategySupervisor()
    converged = await supervisor._converge_live_outbox_terminal(
        cast(LiveRuntime, runtime),
        _live(instance_id, account_id),
    )

    assert len(converged) == 1
    assert converged[0]["intent_id"] == intent.intent_id
    assert converged[0]["result_code"] == "ORDER_EXPIRED"
    assert runtime.cancelled == [(intent.intent_key, core_state.CANCEL_OUTBOX_NOT_DELIVERED)]
    intents = await _intent_rows(db)
    assert intents[0].status == "CANCELLED"
    assert intents[0].cancel_reason == "OUTBOX_NOT_DELIVERED"
    assert intents[0].error_code == "ORDER_EXPIRED"
    _assert_near_utc_now(intents[0].updated_at)

    await supervisor._flush_live(
        cast(LiveRuntime, runtime),
        _live(instance_id, account_id),
    )
    ownership = await _ownership_rows(db)
    assert len(ownership) == 1
    assert ownership[0].released_at is not None
    _assert_near_utc_now(ownership[0].released_at)
    assert Decimal(ownership[0].reserved_qty or 0) == Decimal("0")

    async with db.session() as session:
        audits = list(
            (await session.execute(select(AuditLog).where(AuditLog.action == "strategy.outbox_terminal_converged")))
            .scalars()
            .all()
        )
        risks = list(
            (await session.execute(select(RiskEvent).where(RiskEvent.rule == "OUTBOX_NOT_DELIVERED"))).scalars().all()
        )
    assert len(audits) == 1
    assert audits[0].detail["intent_id"] == intent.intent_id
    assert len(risks) == 1
    assert risks[0].severity == RiskSeverity.HIGH


async def test_terminal_outbox_does_not_override_intent_with_order_row(
    seeded_db: tuple[Database, int, str, list[tuple[str, str, dict[str, object]]]],
) -> None:
    """已有订单行（可能已下发）：outbox 终态不得把 intent 改成 CANCELLED。"""
    db, account_id, instance_id, _audited = seeded_db
    intent = _intent(instance_id=instance_id, account_id=account_id)
    runtime = await _run_publish(instance_id=instance_id, account_id=account_id, intent=intent)
    rows = await _outbox_rows(db)
    outbox_row = rows[0]
    async with db.session() as session:
        session.add(
            Order(
                order_id=outbox_row.order_id,
                idempotency_key=outbox_row.idempotency_key,
                account_id=account_id,
                instance_id=instance_id,
                signal_id=intent.intent_id,
                contract="rb2510",
                symbol="rb",
                direction="LONG",
                offset="OPEN",
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal("3500"),
                status="PENDING",
                filled_quantity=Decimal("0"),
            )
        )
    await _expire_outbox(db, outbox_row.outbox_id, status="REJECTED", result_code="QUOTE_UNAVAILABLE")

    supervisor = strategy_core.StrategySupervisor()
    converged = await supervisor._converge_live_outbox_terminal(
        cast(LiveRuntime, runtime),
        _live(instance_id, account_id),
    )

    assert converged == []
    assert runtime.cancelled == []
    intents = await _intent_rows(db)
    assert intents[0].status == "EXECUTING"


async def test_terminal_outbox_does_not_override_intent_with_order_ids(
    seeded_db: tuple[Database, int, str, list[tuple[str, str, dict[str, object]]]],
) -> None:
    """intent.order_ids 指向的订单已存在：即使 outbox 无对应幂等键也不覆盖。"""
    db, account_id, instance_id, _audited = seeded_db
    intent = _intent(instance_id=instance_id, account_id=account_id)
    async with db.session() as session:
        session.add(
            StrategyOrderIntent(
                intent_id=intent.intent_id,
                intent_key=intent.intent_key,
                instance_id=instance_id,
                account_id=account_id,
                rule_id="s1",
                symbol="rb",
                contract="rb2510",
                action="OPEN",
                direction="LONG",
                quantity_mode="RISK",
                requested_lots=None,
                signal_bar_close_ts=datetime.now(UTC),
                signal_bar_close=Decimal("3500"),
                signal_timeframe="15m",
                execution_timeframe="1m",
                execution_open_ts=datetime.now(UTC),
                status="EXECUTING",
                order_ids="existing-order-1",
            )
        )
        session.add(
            Order(
                order_id="existing-order-1",
                idempotency_key="existing-order-key-1",
                account_id=account_id,
                instance_id=instance_id,
                signal_id=intent.intent_id,
                contract="rb2510",
                symbol="rb",
                direction="LONG",
                offset="OPEN",
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal("3500"),
                status="SUBMITTED",
                filled_quantity=Decimal("0"),
            )
        )
        await session.flush()
        await enqueue_outbox(
            outbox_id=str(uuid.uuid4()),
            source="STRATEGY",
            account_id=account_id,
            instance_id=instance_id,
            idempotency_key="different-key-1",
            contract="rb2510",
            symbol="rb",
            direction="LONG",
            offset="OPEN",
            quantity=Decimal("1"),
            payload={},
            expires_at=datetime.now(UTC) + timedelta(seconds=60),
            signal_id=intent.intent_id,
            session=session,
        )
        await session.execute(
            update(OrderOutbox)
            .where(OrderOutbox.idempotency_key == "different-key-1")
            .values(
                status="DEAD",
                result_code="MAX_ATTEMPTS",
                terminal_at=datetime.now(UTC),
            )
        )

    supervisor = strategy_core.StrategySupervisor()
    runtime = _DbRuntime(instance_id, [intent])
    converged = await supervisor._converge_live_outbox_terminal(
        cast(LiveRuntime, runtime),
        _live(instance_id, account_id),
    )

    assert converged == []
    rows = await _intent_rows(db)
    assert rows[0].status == "EXECUTING"


async def test_terminal_outbox_converges_only_intent_without_order_in_batch(
    seeded_db: tuple[Database, int, str, list[tuple[str, str, dict[str, object]]]],
) -> None:
    """同批多 intent：只有无订单的 intent 收敛，有订单的不得连带跳过。"""
    db, account_id, instance_id, _audited = seeded_db
    intent_with_order = _intent(
        instance_id=instance_id,
        account_id=account_id,
        symbol="rb",
        contract="rb2510",
        key="key-open-a",
        intent_id="intent-open-a",
    )
    intent_without_order = _intent(
        instance_id=instance_id,
        account_id=account_id,
        symbol="cu",
        contract="cu2510",
        key="key-open-b",
        intent_id="intent-open-b",
    )
    async with db.session() as session:
        for item, order_ids in (
            (intent_with_order, "batch-existing-order-1"),
            (intent_without_order, None),
        ):
            session.add(
                StrategyOrderIntent(
                    intent_id=item.intent_id,
                    intent_key=item.intent_key,
                    instance_id=instance_id,
                    account_id=account_id,
                    rule_id="s1",
                    symbol=item.symbol,
                    contract=item.contract,
                    action="OPEN",
                    direction="LONG",
                    quantity_mode="RISK",
                    requested_lots=None,
                    signal_bar_close_ts=datetime.now(UTC),
                    signal_bar_close=Decimal("3500"),
                    signal_timeframe="15m",
                    execution_timeframe="1m",
                    execution_open_ts=datetime.now(UTC),
                    status="EXECUTING",
                    order_ids=order_ids,
                )
            )
        session.add(
            Order(
                order_id="batch-existing-order-1",
                idempotency_key="batch-existing-order-key-1",
                account_id=account_id,
                instance_id=instance_id,
                signal_id=intent_with_order.intent_id,
                contract="rb2510",
                symbol="rb",
                direction="LONG",
                offset="OPEN",
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal("3500"),
                status="SUBMITTED",
                filled_quantity=Decimal("0"),
            )
        )
        await session.flush()
        for item in (intent_with_order, intent_without_order):
            await enqueue_outbox(
                outbox_id=str(uuid.uuid4()),
                source="STRATEGY",
                account_id=account_id,
                instance_id=instance_id,
                idempotency_key=f"batch-key-{item.intent_id}",
                contract=item.contract,
                symbol=item.symbol,
                direction="LONG",
                offset="OPEN",
                quantity=Decimal("1"),
                payload={},
                expires_at=datetime.now(UTC) + timedelta(seconds=60),
                signal_id=item.intent_id,
                session=session,
            )
        await session.execute(
            update(OrderOutbox)
            .where(OrderOutbox.instance_id == instance_id)
            .values(
                status="DEAD",
                result_code="MAX_ATTEMPTS",
                terminal_at=datetime.now(UTC),
            )
        )

    supervisor = strategy_core.StrategySupervisor()
    runtime = _DbRuntime(instance_id, [intent_with_order, intent_without_order])
    converged = await supervisor._converge_live_outbox_terminal(
        cast(LiveRuntime, runtime),
        _live(instance_id, account_id),
    )

    # 只收敛无订单的 intent；有订单的交给订单投影，runtime 也不取消。
    assert [item["intent_id"] for item in converged] == [intent_without_order.intent_id]
    assert runtime.cancelled == [(intent_without_order.intent_key, core_state.CANCEL_OUTBOX_NOT_DELIVERED)]
    rows = {row.intent_id: row for row in await _intent_rows(db)}
    assert rows[intent_without_order.intent_id].status == "CANCELLED"
    assert rows[intent_without_order.intent_id].cancel_reason == ("OUTBOX_NOT_DELIVERED")
    _assert_near_utc_now(rows[intent_without_order.intent_id].updated_at)
    assert rows[intent_with_order.intent_id].status == "EXECUTING"


async def test_stop_cancels_pending_claimed_strategy_outbox_only(
    seeded_db: tuple[Database, int, str, list[tuple[str, str, dict[str, object]]]],
) -> None:
    """停止只取消 PENDING/CLAIMED 策略 ORDER outbox；PUBLISHED/CANCEL 行保持。

    S-1 回归：CANCEL 行与策略下单行同 source/instance（撤策略单），
    producer 取消不得命中，否则撤单被静默丢弃、活动单不会被撤。
    """
    db, account_id, instance_id, _audited = seeded_db
    statuses = ["PENDING", "CLAIMED", "PUBLISHED"]
    cancel_statuses = ["PENDING", "CLAIMED", "PUBLISHED"]
    async with db.session() as session:
        for symbol in ("rb", "cu"):
            session.add(
                StrategyPositionOwnership(
                    instance_id=instance_id,
                    account_id=account_id,
                    symbol=symbol,
                    contract=f"{symbol}2510",
                    direction="LONG",
                    rule_id="s1",
                    opened_qty=Decimal("1"),
                    remaining_qty=Decimal("0"),
                    reserved_qty=Decimal("1"),
                    acquired_at=datetime.now(UTC),
                )
            )
        for index, status in enumerate(statuses):
            row = await enqueue_outbox(
                outbox_id=str(uuid.uuid4()),
                source="STRATEGY",
                account_id=account_id,
                instance_id=instance_id,
                idempotency_key=f"stop-key-{index}",
                contract="rb2510" if index < 2 else "cu2510",
                symbol="rb" if index < 2 else "cu",
                direction="LONG",
                offset="OPEN",
                quantity=Decimal("1"),
                payload={},
                expires_at=datetime.now(UTC) + timedelta(seconds=60),
                signal_id=f"intent-stop-{index}",
                session=session,
            )
            row.status = status
        # 同实例、同策略来源的撤单行（symbol=ag，无 ownership，互不干扰）。
        for index in range(len(cancel_statuses)):
            target_id = f"stop-cancel-target-{index}"
            session.add(
                Order(
                    order_id=target_id,
                    idempotency_key=f"stop-cancel-order-key-{index}",
                    account_id=account_id,
                    instance_id=instance_id,
                    contract=f"ag26{index:02d}",
                    symbol="ag",
                    direction="LONG",
                    offset="OPEN",
                    quantity=Decimal("1"),
                    price_type="LIMIT",
                    limit_price=Decimal("5000"),
                    status="SUBMITTED",
                    filled_quantity=Decimal("0"),
                )
            )
        await session.flush()
        for index, status in enumerate(cancel_statuses):
            cancel_row, created = await enqueue_cancel(
                session,
                outbox_id=f"stop-cancel-outbox-{index}",
                target_order_id=f"stop-cancel-target-{index}",
                account_id=account_id,
                actor="tester",
                reason="unit",
                now=datetime.now(UTC),
            )
            assert created is True
            cancel_row.status = status

    async with db.session() as session:
        await cancel_intents_for_instance_in_session(session, instance_id, reason="test stop", actor="tester")

    rows = await _outbox_rows(db)
    by_key = {row.idempotency_key: row for row in rows}
    assert by_key["stop-key-0"].status == "CANCELLED"
    assert by_key["stop-key-0"].result_code == "INSTANCE_STOPPED"
    assert by_key["stop-key-1"].status == "CANCELLED"
    assert by_key["stop-key-1"].result_code == "INSTANCE_STOPPED"
    assert by_key["stop-key-2"].status == "PUBLISHED"
    cancel_by_target = {str(row.target_order_id): row for row in rows if row.command_type == "CANCEL"}
    assert len(cancel_by_target) == 3
    for index, status in enumerate(cancel_statuses):
        cancel_row = cancel_by_target[f"stop-cancel-target-{index}"]
        assert cancel_row.status == status
        assert cancel_row.result_code is None
    ownership = {row.symbol: row for row in await _ownership_rows(db)}
    assert len(ownership) == 2
    # rb 已无订单/在途 outbox → 纯占位释放；cu 仍有 PUBLISHED 在途 → 保留占位。
    assert ownership["rb"].released_at is not None
    _assert_near_utc_now(ownership["rb"].released_at)
    assert Decimal(ownership["rb"].reserved_qty or 0) == Decimal("0")
    assert ownership["cu"].released_at is None
    assert Decimal(ownership["cu"].reserved_qty or 0) == Decimal("1")
    async with db.session() as session:
        audits = list(
            (await session.execute(select(AuditLog).where(AuditLog.action == "order_outbox.cancelled"))).scalars().all()
        )
    assert len(audits) == 1
    assert audits[0].detail["trigger"] == "INSTANCE_CANCEL"


async def test_restart_cancels_pending_intent_outbox_keeps_executing(
    seeded_db: tuple[Database, int, str, list[tuple[str, str, dict[str, object]]]],
) -> None:
    """重启：PENDING intent 的 outbox 同事务 CANCELLED；EXECUTING 的不取消。"""
    db, account_id, instance_id, _audited = seeded_db
    async with db.session() as session:
        session.add(
            StrategyOrderIntent(
                intent_id="intent-pending-1",
                intent_key="key-pending-1",
                instance_id=instance_id,
                account_id=account_id,
                rule_id="s1",
                symbol="rb",
                contract="rb2510",
                action="OPEN",
                direction="LONG",
                quantity_mode="RISK",
                requested_lots=None,
                signal_bar_close_ts=datetime.now(UTC),
                signal_bar_close=Decimal("3500"),
                signal_timeframe="15m",
                execution_timeframe="1m",
                execution_open_ts=datetime.now(UTC),
                status="PENDING",
                order_ids=None,
            )
        )
        session.add(
            StrategyOrderIntent(
                intent_id="intent-exec-1",
                intent_key="key-exec-1",
                instance_id=instance_id,
                account_id=account_id,
                rule_id="s1",
                symbol="rb",
                contract="rb2510",
                action="CLOSE",
                direction="LONG",
                quantity_mode="ALL",
                requested_lots=None,
                signal_bar_close_ts=datetime.now(UTC),
                signal_bar_close=Decimal("3500"),
                signal_timeframe="15m",
                execution_timeframe="1m",
                execution_open_ts=datetime.now(UTC),
                status="EXECUTING",
                order_ids=None,
            )
        )
        for index, status in enumerate(["PENDING", "PUBLISHED"]):
            row = await enqueue_outbox(
                outbox_id=str(uuid.uuid4()),
                source="STRATEGY",
                account_id=account_id,
                instance_id=instance_id,
                idempotency_key=f"restart-key-{index}",
                contract="rb2510",
                symbol="rb",
                direction="LONG",
                offset="OPEN" if index == 0 else "CLOSE",
                quantity=Decimal("1"),
                payload={},
                expires_at=datetime.now(UTC) + timedelta(seconds=60),
                signal_id=("intent-pending-1" if index == 0 else "intent-exec-1"),
                session=session,
            )
            row.status = status

    async with db.session() as session:
        report = await recover_instance_intents(session, instance_id=instance_id, account_id=account_id)

    assert report.cancelled_pending == 1
    rows = await _outbox_rows(db)
    by_key = {row.idempotency_key: row for row in rows}
    assert by_key["restart-key-0"].status == "CANCELLED"
    assert by_key["restart-key-0"].result_code == "RESTART_DROPPED"
    assert by_key["restart-key-1"].status == "PUBLISHED"


async def test_resting_ttl_expiry_writes_cancel_outbox(
    seeded_db: tuple[Database, int, str, list[tuple[str, str, dict[str, object]]]],
) -> None:
    """B-02 P2b：cancel_requested_at 的 resting 已挂单 → 写 CANCEL outbox（幂等）。"""
    db, account_id, instance_id, _audited = seeded_db
    base = _intent(
        instance_id=instance_id, account_id=account_id, key="key-resting-cancel", intent_id="intent-resting-cancel"
    )
    resting = replace(
        base,
        order_kind="RESTING_LIMIT",
        limit_price=Decimal("3490"),
        ttl_bars=2,
        ttl_remaining=0,
        client_order_id="R-1",
        cancel_requested_at=datetime(2026, 1, 5, 9, 17),
    )
    await _run_publish(instance_id=instance_id, account_id=account_id, intent=resting)
    rows = await _outbox_rows(db)
    assert len(rows) == 1
    order_outbox = rows[0]
    assert order_outbox.command_type == "ORDER"

    async with db.session() as session:
        session.add(
            Order(
                order_id=order_outbox.order_id,
                idempotency_key=order_outbox.idempotency_key,
                account_id=account_id,
                instance_id=instance_id,
                signal_id=resting.intent_id,
                contract="rb2510",
                symbol="rb",
                direction="LONG",
                offset="OPEN",
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal("3490"),
                status="PENDING",
                filled_quantity=Decimal("0"),
            )
        )
    cancel_intent = replace(resting, order_ids=order_outbox.order_id)
    fake_runtime = SimpleNamespace(resting_cancel_requests=lambda: (cancel_intent,))
    supervisor = strategy_core.StrategySupervisor()
    await supervisor._apply_resting_cancels(
        cast(LiveRuntime, fake_runtime),
        _live(instance_id, account_id),
    )
    cancels = [row for row in await _outbox_rows(db) if row.command_type == "CANCEL"]
    assert len(cancels) == 1
    assert cancels[0].target_order_id == order_outbox.order_id
    assert cancels[0].account_id == account_id
    assert cancels[0].payload.get("reason") == "RESTING_TTL_EXPIRED"

    # 重复调用走 enqueue_cancel 幂等返回既有在途行，不新增第二行。
    await supervisor._apply_resting_cancels(
        cast(LiveRuntime, fake_runtime),
        _live(instance_id, account_id),
    )
    cancels_again = [row for row in await _outbox_rows(db) if row.command_type == "CANCEL"]
    assert len(cancels_again) == 1


async def test_resting_cancel_waits_for_order_projection_and_retries(
    seeded_db: tuple[Database, int, str, list[tuple[str, str, dict[str, object]]]],
) -> None:
    """B-02 P2b 评审修复：orders 行未就绪时撤单跳过；投影出现后重试即可写 CANCEL。"""
    db, account_id, instance_id, _audited = seeded_db
    base = _intent(
        instance_id=instance_id, account_id=account_id, key="key-resting-retry", intent_id="intent-resting-retry"
    )
    resting = replace(
        base,
        order_kind="RESTING_LIMIT",
        limit_price=Decimal("3490"),
        ttl_bars=2,
        ttl_remaining=0,
        client_order_id="R-RETRY",
        cancel_requested_at=datetime(2026, 1, 5, 9, 17),
    )
    await _run_publish(instance_id=instance_id, account_id=account_id, intent=resting)
    order_outbox = (await _outbox_rows(db))[0]
    cancel_intent = replace(resting, order_ids=order_outbox.order_id)
    fake_runtime = SimpleNamespace(resting_cancel_requests=lambda: (cancel_intent,))
    supervisor = strategy_core.StrategySupervisor()
    await supervisor._apply_resting_cancels(cast(LiveRuntime, fake_runtime), _live(instance_id, account_id))
    assert [row for row in await _outbox_rows(db) if row.command_type == "CANCEL"] == []

    async with db.session() as session:
        session.add(
            Order(
                order_id=order_outbox.order_id,
                idempotency_key=order_outbox.idempotency_key,
                account_id=account_id,
                instance_id=instance_id,
                signal_id=resting.intent_id,
                contract="rb2510",
                symbol="rb",
                direction="LONG",
                offset="OPEN",
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal("3490"),
                status="PENDING",
                filled_quantity=Decimal("0"),
            )
        )
    await supervisor._apply_resting_cancels(cast(LiveRuntime, fake_runtime), _live(instance_id, account_id))
    cancels = [row for row in await _outbox_rows(db) if row.command_type == "CANCEL"]
    assert len(cancels) == 1
    assert cancels[0].target_order_id == order_outbox.order_id
