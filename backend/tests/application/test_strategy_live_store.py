"""B8-C1：replay/sandbox 的 intent 与状态事件持久化（幂等/终态保护）。

不启动运行时 supervisor；只验证 ``strategy_order_intents`` /
``strategy_state_events`` 的落库投影。
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from futures_trading.trading.application.dtos import Bar
from futures_trading.trading.application.strategy_live_runtime import (
    IrLiveRuntime,
    LiveIntent,
    OwnershipView,
    SymbolStateSnapshot,
    create_live_runtime,
    load_live_spec,
)
from futures_trading.trading.application.strategy_live_store import (
    AUDIT_INTENT_CONFLICT,
    RISK_INTENT_CONFLICT,
    load_runtime_snapshot,
    persist_events,
    persist_intents,
    persist_ownership,
    persist_symbol_states,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    RiskEvent,
    StrategyOrderIntent,
    StrategyPositionOwnership,
    StrategyStateEvent,
)

pytestmark = pytest.mark.db

BASE = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)


def _bar(symbol: str, minutes: int, ts: datetime, price: str) -> Bar:
    value = Decimal(price)
    return Bar(
        symbol=symbol,
        interval_minutes=minutes,
        ts=ts,
        open=value,
        high=value + Decimal("5"),
        low=value - Decimal("5"),
        close=value,
        volume=Decimal("100"),
        contract=f"{symbol}2510",
        final=True,
    )


def _plan() -> dict[str, object]:
    return {
        "schema_version": 1,
        "source": "form_generated",
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "s1",
                "name": "s1",
                "summary": "规则 s1",
                "execution": {"timeframe": "1m", "mode": "next_open"},
            }
        ],
    }


def _ir() -> dict[str, object]:
    return {
        "schema_version": 1,
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "s1",
                "enabled": True,
                "timeframes": ["15m"],
                "evaluate_on": ["15m"],
                "conditions": {
                    "op": "CMP",
                    "left": {"kind": "BAR_FIELD", "field": "close", "tf": "15m"},
                    "cmp": "GT",
                    "right": {"kind": "CONST", "value": "0"},
                },
                "actions": [{"type": "OPEN", "direction": "LONG", "lots": 1}],
                "execution": {"mode": "next_open"},
                "cooldown": {
                    "after_open_bars": 0,
                    "after_close_bars": 0,
                    "scope": "entry",
                },
                "params": {},
            }
        ],
        "position_policy": {
            "ownership": "open_rule",
            "reverse": False,
            "stack": False,
            "adopt_external": False,
            "max_open_per_symbol": 1,
        },
    }


def _runtime() -> IrLiveRuntime:
    signal = _bar("rb", 15, BASE, "3500")
    execution = [
        _bar("rb", 1, BASE + timedelta(minutes=index), str(3500 + index))
        for index in range(1, 21)
    ]
    spec = load_live_spec(
        instance_id="si-live-store",
        kind="IR",
        plan=_plan(),
        ir=_ir(),
        initial_capital=Decimal("1000000"),
    )
    runtime = create_live_runtime(
        spec, bars={("rb", "15m"): [signal], ("rb", "1m"): execution}
    )
    assert isinstance(runtime, IrLiveRuntime)
    runtime.register_bar(signal)
    runtime.on_signal_bar(signal, "s1")
    return runtime


async def test_persist_intents_is_idempotent_and_keeps_terminal(db: Database) -> None:
    runtime = _runtime()
    pending = runtime.drain_intents()
    assert len(pending) == 1 and pending[0].status == "PENDING"

    async with db.session() as session:
        result = await persist_intents(session, pending)
    assert result == {
        "inserted": 1,
        "updated": 0,
        "skipped": 0,
        "skipped_keys": [],
    }

    async with db.session() as session:
        row = (
            await session.execute(
                select(StrategyOrderIntent).where(
                    StrategyOrderIntent.intent_key == pending[0].intent_key
                )
            )
        ).scalar_one()
        assert row.instance_id == "si-live-store"
        assert row.rule_id == "s1"
        assert row.action == "OPEN"
        assert row.status == "PENDING"
        assert row.quantity_mode == "RISK"
        assert row.signal_timeframe == "15m"
        assert row.execution_timeframe == "1m"

    # 同一快照重复写：不新增行、不重复下单。
    async with db.session() as session:
        again = await persist_intents(session, pending)
    assert again == {
        "inserted": 0,
        "updated": 0,
        "skipped": 1,
        "skipped_keys": [],
    }

    runtime.finalize()
    cancelled = runtime.drain_intents()
    assert cancelled and cancelled[0].status == "CANCELLED"
    async with db.session() as session:
        updated = await persist_intents(session, cancelled)
    assert updated == {
        "inserted": 0,
        "updated": 1,
        "skipped": 0,
        "skipped_keys": [],
    }

    async with db.session() as session:
        row = (
            await session.execute(
                select(StrategyOrderIntent).where(
                    StrategyOrderIntent.intent_key == cancelled[0].intent_key
                )
            )
        ).scalar_one()
        assert row.status == "CANCELLED"
        assert row.cancel_reason == "EXECUTION_BAR_MISSING"


async def test_persist_intents_keeps_code_protection_prices(db: Database) -> None:
    """C3 P0：CODE open 的绝对止损/止盈随 intent 落库，不被静默丢弃。"""
    intent = replace(
        _pending_intent(rule_id="s1", intent_key="key-protect", instance_id="si-protect"),
        quantity_mode="RISK",
        stop_loss_price=Decimal("3400"),
        take_profit_price=Decimal("3600"),
    )
    async with db.session() as session:
        assert await persist_intents(session, [intent]) == {
            "inserted": 1,
            "updated": 0,
            "skipped": 0,
            "skipped_keys": [],
        }
    async with db.session() as session:
        row = (
            await session.execute(
                select(StrategyOrderIntent).where(
                    StrategyOrderIntent.intent_key == "key-protect"
                )
            )
        ).scalar_one()
        assert Decimal(str(row.stop_loss_price)) == Decimal("3400")
        assert Decimal(str(row.take_profit_price)) == Decimal("3600")


async def test_terminal_intent_is_not_overwritten_by_active_snapshot(db: Database) -> None:
    runtime = _runtime()
    pending = runtime.drain_intents()
    runtime.finalize()
    terminal = runtime.drain_intents()
    async with db.session() as session:
        await persist_intents(session, terminal)
        # 乱序重放旧 PENDING 快照：不得把终态改回活动态。
        result = await persist_intents(session, pending)
    assert result == {
        "inserted": 0,
        "updated": 0,
        "skipped": 1,
        "skipped_keys": [],
    }

    async with db.session() as session:
        row = (
            await session.execute(
                select(StrategyOrderIntent).where(
                    StrategyOrderIntent.intent_key == pending[0].intent_key
                )
            )
        ).scalar_one()
        assert row.status == "CANCELLED"


async def test_persist_events_is_idempotent_and_json_safe(db: Database) -> None:
    runtime = _runtime()
    events = runtime.drain_events()
    assert events
    async with db.session() as session:
        inserted = await persist_events(
            session, instance_id="si-live-store", events=events
        )
    assert inserted == len(events)

    async with db.session() as session:
        rows = list(
            (
                await session.execute(
                    select(StrategyStateEvent)
                    .where(StrategyStateEvent.instance_id == "si-live-store")
                    .order_by(StrategyStateEvent.seq)
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == len(events)
        assert rows[0].seq == events[0].seq
        # payload 已转 JSON 安全（datetime/Decimal 不交给驱动猜）。
        json.dumps([row.payload for row in rows])

    async with db.session() as session:
        repeated = await persist_events(
            session, instance_id="si-live-store", events=events
        )
    assert repeated == 0


def _pending_intent(
    *,
    rule_id: str,
    intent_key: str,
    action: str = "OPEN",
    instance_id: str = "si-live-unique",
) -> LiveIntent:
    """构造同 instance/symbol 下的活动 intent（跨 rule 冲突用）。"""
    return LiveIntent(
        intent_id=f"intent-{intent_key}",
        intent_key=intent_key,
        instance_id=instance_id,
        account_id=7,
        rule_id=rule_id,
        symbol="rb",
        contract="rb2510",
        action=action,
        direction="LONG",
        quantity=Decimal("1"),
        quantity_mode="RISK" if action == "OPEN" else "ALL",
        requested_lots=None,
        signal_bar_close_ts=BASE,
        signal_bar_close=Decimal("3500"),
        signal_timeframe="15m",
        execution_timeframe="1m",
        execution_open_ts=BASE + timedelta(minutes=1),
        status="PENDING",
    )


async def test_active_open_conflict_is_skipped_with_audit_and_risk(
    db: Database,
) -> None:
    """活动唯一索引按 (instance,symbol,action,account) 生效：跨 rule 的第二个
    活动 OPEN 受控跳过（不抛 IntegrityError），并写 audit + risk 证据。
    """
    first = _pending_intent(rule_id="s1", intent_key="key-s1")
    second = _pending_intent(rule_id="s2", intent_key="key-s2")
    async with db.session() as session:
        assert await persist_intents(session, [first]) == {
            "inserted": 1,
            "updated": 0,
            "skipped": 0,
            "skipped_keys": [],
        }
    async with db.session() as session:
        assert await persist_intents(session, [second]) == {
            "inserted": 0,
            "updated": 0,
            "skipped": 1,
            "skipped_keys": ["key-s2"],
        }

    async with db.session() as session:
        rows = list(
            (
                await session.execute(
                    select(StrategyOrderIntent).where(
                        StrategyOrderIntent.instance_id == "si-live-unique"
                    )
                )
            )
            .scalars()
            .all()
        )
        audits = list(
            (
                await session.execute(
                    select(AuditLog).where(AuditLog.action == AUDIT_INTENT_CONFLICT)
                )
            )
            .scalars()
            .all()
        )
        risks = list(
            (
                await session.execute(
                    select(RiskEvent).where(RiskEvent.rule == RISK_INTENT_CONFLICT)
                )
            )
            .scalars()
            .all()
        )
    assert [row.rule_id for row in rows] == ["s1"]
    assert len(audits) == 1
    assert audits[0].detail["conflict_intent_key"] == "key-s1"
    assert len(risks) == 1
    assert risks[0].instance_id == "si-live-unique"


async def test_active_open_race_conflict_rolls_back_savepoint(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """预检与插入之间被并发抢占：savepoint 捕获 IntegrityError 后跳过，
    不把异常抛给 supervisor，且证据仍随外层事务提交。
    """
    from futures_trading.trading.application import strategy_live_store

    first = _pending_intent(
        rule_id="s1", intent_key="race-s1", instance_id="si-live-race"
    )
    second = _pending_intent(
        rule_id="s2", intent_key="race-s2", instance_id="si-live-race"
    )

    async def no_conflict(*_args: object, **_kwargs: object) -> None:
        # 模拟并发会话在预检后、插入前占用活动键（预检查不到）。
        return None

    monkeypatch.setattr(
        strategy_live_store, "_active_intent_conflict", no_conflict
    )
    async with db.session() as session:
        assert await persist_intents(session, [first]) == {
            "inserted": 1,
            "updated": 0,
            "skipped": 0,
            "skipped_keys": [],
        }
    async with db.session() as session:
        assert await persist_intents(session, [second]) == {
            "inserted": 0,
            "updated": 0,
            "skipped": 1,
            "skipped_keys": ["race-s2"],
        }

    async with db.session() as session:
        rows = list(
            (
                await session.execute(
                    select(StrategyOrderIntent).where(
                        StrategyOrderIntent.instance_id == "si-live-race"
                    )
                )
            )
            .scalars()
            .all()
        )
        audits = list(
            (
                await session.execute(
                    select(AuditLog).where(AuditLog.action == AUDIT_INTENT_CONFLICT)
                )
            )
            .scalars()
            .all()
        )
    assert [row.intent_key for row in rows] == ["race-s1"]
    assert any(row.detail["intent_key"] == "race-s2" for row in audits)


async def test_active_close_conflict_is_skipped_without_crash(db: Database) -> None:
    """同 instance/symbol 的第二个活动 CLOSE 必须受控跳过：重复平仓的最后
    一道持久化兜底不得把 IntegrityError 抛给 supervisor。
    """
    first = _pending_intent(
        rule_id="s1",
        intent_key="close-s1",
        action="CLOSE",
        instance_id="si-live-close-unique",
    )
    second = _pending_intent(
        rule_id="s2",
        intent_key="close-s2",
        action="CLOSE",
        instance_id="si-live-close-unique",
    )
    async with db.session() as session:
        assert await persist_intents(session, [first, second]) == {
            "inserted": 1,
            "updated": 0,
            "skipped": 1,
            "skipped_keys": ["close-s2"],
        }
    async with db.session() as session:
        rows = list(
            (
                await session.execute(
                    select(StrategyOrderIntent).where(
                        StrategyOrderIntent.instance_id == "si-live-close-unique"
                    )
                )
            )
            .scalars()
            .all()
        )
    assert [(row.intent_key, row.action) for row in rows] == [("close-s1", "CLOSE")]


async def test_non_active_integrity_error_is_not_swallowed(db: Database) -> None:
    """只有活动唯一索引受控跳过；intent_id 等其它约束冲突必须抛出。"""
    from dataclasses import replace

    from sqlalchemy.exc import IntegrityError

    first = _pending_intent(
        rule_id="s1", intent_key="dup-id-s1", instance_id="si-live-other-unique"
    )
    second = replace(
        first,
        rule_id="s2",
        intent_key="dup-id-s2",
        instance_id="si-live-other-unique-2",
    )
    async with db.session() as session:
        assert await persist_intents(session, [first]) == {
            "inserted": 1,
            "updated": 0,
            "skipped": 0,
            "skipped_keys": [],
        }
    with pytest.raises(IntegrityError):
        async with db.session() as session:
            await persist_intents(session, [second])

    async with db.session() as session:
        rows = list(
            (
                await session.execute(
                    select(StrategyOrderIntent).where(
                        StrategyOrderIntent.instance_id == "si-live-other-unique"
                    )
                )
            )
            .scalars()
            .all()
        )
    assert [row.intent_key for row in rows] == ["dup-id-s1"]


def _ownership_view(remaining: str = "1") -> OwnershipView:
    return OwnershipView(
        symbol="rb",
        contract="rb2510",
        rule_id="s1",
        direction="LONG",
        opened_qty=Decimal("1"),
        remaining_qty=Decimal(remaining),
        acquired_at=BASE,
    )


async def test_persist_ownership_upserts_and_releases_flat(db: Database) -> None:
    async with db.session() as session:
        first = await persist_ownership(
            session,
            instance_id="si-live-ownership",
            account_id=7,
            active=[_ownership_view()],
        )
    assert first == {"inserted": 1, "updated": 0, "released": 0, "skipped": 0}

    async with db.session() as session:
        second = await persist_ownership(
            session,
            instance_id="si-live-ownership",
            account_id=7,
            active=[_ownership_view("0.5")],
        )
    assert second == {"inserted": 0, "updated": 1, "released": 0, "skipped": 0}

    async with db.session() as session:
        third = await persist_ownership(
            session,
            instance_id="si-live-ownership",
            account_id=7,
            active=[],
        )
    assert third == {"inserted": 0, "updated": 0, "released": 1, "skipped": 0}

    async with db.session() as session:
        rows = list(
            (
                await session.execute(
                    select(StrategyPositionOwnership).where(
                        StrategyPositionOwnership.instance_id == "si-live-ownership"
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1
    assert rows[0].remaining_qty == Decimal("0")
    assert rows[0].released_at is not None
    assert rows[0].release_reason == "FLAT"


async def test_load_runtime_snapshot_restores_state_ownership_and_seq(
    db: Database,
) -> None:
    state = SymbolStateSnapshot(
        symbol="rb",
        rule_id="s1",
        machine_state="LONG",
        phase="持仓",
        reason="test",
        last_bars={"15m": BASE},
        cooldown={"last_open_index": 2},
        user_state={"phase": "持仓"},
    )
    runtime = _runtime()
    events = runtime.drain_events()
    async with db.session() as session:
        await persist_symbol_states(
            session, instance_id="si-live-snapshot", states=[state]
        )
        await persist_ownership(
            session,
            instance_id="si-live-snapshot",
            account_id=7,
            active=[_ownership_view()],
        )
        await persist_events(
            session, instance_id="si-live-snapshot", events=events, account_id=7
        )
    async with db.session() as session:
        snapshot = await load_runtime_snapshot(
            session, instance_id="si-live-snapshot", kind="IR"
        )
    assert snapshot.instance_id == "si-live-snapshot"
    assert snapshot.last_event_seq >= events[-1].seq
    assert snapshot.watermark == max(event.ts for event in events)
    assert snapshot.ownership[0].symbol == "rb"
    assert snapshot.states[0].machine_state == "LONG"
    assert snapshot.states[0].cooldown == {"last_open_index": 2}
    decided = {(item.symbol, item.timeframe, item.rule_id) for item in snapshot.decided}
    assert ("rb", "15m", "s1") in decided


async def _seed_instance(db: Database, instance_id: str, *, last_event_seq: int = 0) -> None:
    """建最小 Strategy + StrategyInstance（ownership 版本读取实例水位）。"""
    from futures_trading.trading.infrastructure.persistence.models import (
        Strategy,
        StrategyInstance,
    )

    async with db.session() as session:
        strategy = Strategy(
            strategy_id=f"stg-{instance_id}",
            name=instance_id,
            type="USER",
            universe=["rb"],
            status="READY",
        )
        session.add(strategy)
        await session.flush()
        session.add(
            StrategyInstance(
                instance_id=instance_id,
                strategy_pk=strategy.id,
                param_version=1,
                mode="SIM",
                status="STOPPED",
                subscriptions=[{"symbol": "rb", "interval": "15m"}],
                state={},
                capital_slice=Decimal("1000000"),
                slice_peak=Decimal("1000000"),
                last_event_seq=last_event_seq,
            )
        )


async def test_symbol_state_version_prevents_stale_overwrite(db: Database) -> None:
    """P0-4：旧 version 的 symbol_state 快照不得回退新状态。"""
    latest = SymbolStateSnapshot(
        symbol="rb", rule_id="s1", machine_state="LONG", user_state={"phase": "LONG"}
    )
    stale = SymbolStateSnapshot(
        symbol="rb", rule_id="s1", machine_state="FLAT", user_state={"phase": "FLAT"}
    )
    async with db.session() as session:
        assert await persist_symbol_states(
            session, instance_id="si-live-ver", states=[latest], version=5
        ) == {"inserted": 1, "updated": 0, "skipped": 0}
        assert await persist_symbol_states(
            session, instance_id="si-live-ver", states=[stale], version=3
        ) == {"inserted": 0, "updated": 0, "skipped": 1}
    from futures_trading.trading.infrastructure.persistence.models import (
        StrategySymbolState,
    )

    async with db.session() as session:
        row = (
            await session.execute(
                select(StrategySymbolState).where(
                    StrategySymbolState.instance_id == "si-live-ver"
                )
            )
        ).scalar_one()
    assert row.machine_state == "LONG"
    assert row.last_event_seq == 5


async def test_ownership_version_skips_stale_snapshot(db: Database) -> None:
    """P0-4：旧 version 的 ownership 快照不得覆盖新 remaining_qty。"""
    await _seed_instance(db, "si-live-own-ver", last_event_seq=5)
    async with db.session() as session:
        await persist_ownership(
            session,
            instance_id="si-live-own-ver",
            account_id=7,
            active=[_ownership_view("0.5")],
            version=5,
        )
    async with db.session() as session:
        result = await persist_ownership(
            session,
            instance_id="si-live-own-ver",
            account_id=7,
            active=[_ownership_view("1")],
            version=3,
        )
    assert result["skipped"] == 1
    async with db.session() as session:
        row = (
            await session.execute(
                select(StrategyPositionOwnership).where(
                    StrategyPositionOwnership.instance_id == "si-live-own-ver"
                )
            )
        ).scalar_one()
    assert row.remaining_qty == Decimal("0.5")


async def test_released_ownership_is_not_resurrected_by_stale_snapshot(
    db: Database,
) -> None:
    """P0-4：已 FLAT 释放的 symbol 不得被旧活动快照复活。"""
    await _seed_instance(db, "si-live-own-flat", last_event_seq=9)
    released_at = BASE + timedelta(minutes=10)
    async with db.session() as session:
        await persist_ownership(
            session,
            instance_id="si-live-own-flat",
            account_id=7,
            active=[_ownership_view()],
            now=released_at - timedelta(minutes=5),
            version=9,
        )
    async with db.session() as session:
        assert await persist_ownership(
            session,
            instance_id="si-live-own-flat",
            account_id=7,
            active=[],
            now=released_at,
            version=10,
        ) == {"inserted": 0, "updated": 0, "released": 1, "skipped": 0}
    # 旧快照（acquired_at 早于 released_at）不得复活活动行。
    async with db.session() as session:
        result = await persist_ownership(
            session,
            instance_id="si-live-own-flat",
            account_id=7,
            active=[_ownership_view()],
            now=released_at + timedelta(minutes=1),
            version=10,
        )
    assert result == {"inserted": 0, "updated": 0, "released": 0, "skipped": 1}
    async with db.session() as session:
        rows = list(
            (
                await session.execute(
                    select(StrategyPositionOwnership).where(
                        StrategyPositionOwnership.instance_id == "si-live-own-flat"
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1
    assert rows[0].released_at is not None
    assert rows[0].remaining_qty == Decimal("0")
