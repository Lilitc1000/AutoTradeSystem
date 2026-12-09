"""replay/sandbox 的 intent 与状态事件持久化（幂等/终态保护）。

不启动运行时 supervisor；只验证 ``strategy_order_intents`` /
``strategy_state_events`` 的落库投影。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from futures_trading.common.market_data_dto import Bar
from futures_trading.common.risk_severity import RiskSeverity
from futures_trading.trading.application.strategy.live.strategy_live_runtime import (
    CodeLiveRuntime,
    IrLiveRuntime,
    LiveIntent,
    OwnershipView,
    SymbolStateSnapshot,
    create_live_runtime,
    load_live_spec,
)
from futures_trading.trading.application.strategy.live.strategy_live_store import (
    AUDIT_INTENT_CONFLICT,
    AUDIT_OWNERSHIP_CONFLICT,
    RESERVATION_RELEASE_REASON,
    RISK_INTENT_CONFLICT,
    RISK_OWNERSHIP_CONFLICT,
    OwnershipReservation,
    load_runtime_snapshot,
    persist_events,
    persist_intents,
    persist_ownership,
    persist_runtime_progress,
    persist_symbol_states,
    reserve_open_ownership,
    to_local_naive,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    RiskEvent,
    StrategyInstance,
    StrategyOrderIntent,
    StrategyPositionOwnership,
    StrategyStateEvent,
)

pytestmark = pytest.mark.db

BASE = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)


def test_to_local_naive_converts_cst_boundary_without_plus_eight() -> None:
    """DB aware → 本地 naive：UTC 16:00 才跨 CST 自然日，naive 原样不 +8。"""
    assert to_local_naive(datetime(2026, 11, 3, 15, 59, 59, tzinfo=UTC)) == datetime(
        2026, 11, 3, 23, 59, 59
    )
    assert to_local_naive(datetime(2026, 11, 3, 16, 0, tzinfo=UTC)) == datetime(
        2026, 11, 4, 0, 0
    )
    assert to_local_naive(datetime(2026, 11, 3, 21, 0)) == datetime(2026, 11, 3, 21, 0)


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
    from futures_trading.trading.application.strategy.live import strategy_live_store as strategy_live_store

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
    """旧 version 的 symbol_state 快照不得回退新状态。"""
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
    """旧 version 的 ownership 快照不得覆盖新 remaining_qty。"""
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
    """已 FLAT 释放的 symbol 不得被旧活动快照复活。"""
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


# ---------------------------------------------------------------- C5 冒烟
# 真实 PG 保存 → 启动 → 首根 bar → flush → 重启恢复：覆盖 timestamptz aware
# 读出与运行时 naive 本地时间混比导致的两处 P0 崩溃，并验证往返无 8 小时漂移。
SMOKE_BASE = datetime(2026, 1, 5, 9, 0)  # 本地 naive 日盘开盘

CODE_SMOKE = (
    "from futures_trading.strategy_sdk import Strategy\n"
    "\n"
    "class S(Strategy):\n"
    "    def on_bar(self, ctx, bar):\n"
    "        if ctx.position(bar.symbol) is None:\n"
    "            ctx.open(bar.symbol, \"LONG\", lots=1)\n"
)


def _smoke_payload() -> tuple[Bar, dict[tuple[str, str], list[Bar]]]:
    """首根 15m 信号（09:15 收盘 09:30）+ 之前的 1m 执行历史。

    历史只到 09:14（水位 09:15），首根信号 bar 才会被当作新 bar；若历史已
    覆盖到 09:30，运行时会按 LATE_BAR_DROPPED 正确拒绝，冒烟就测不到首根。
    """
    signal = _bar("rb", 15, SMOKE_BASE + timedelta(minutes=15), "3500")
    execution = [
        _bar("rb", 1, SMOKE_BASE + timedelta(minutes=index), str(3500 + index))
        for index in range(1, 15)
    ]
    return signal, {("rb", "1m"): execution}


async def _flush_live_smoke(
    db: Database, runtime: IrLiveRuntime | CodeLiveRuntime, instance_id: str
) -> None:
    """按 ``strategy_core._flush_live`` 的真实顺序落库（真实 PG）。"""
    events = runtime.drain_events()
    intents = runtime.drain_intents()
    snapshot = runtime.export_snapshot()
    async with db.session() as session:
        if events:
            await persist_events(
                session, instance_id=instance_id, events=events, account_id=7
            )
        if intents:
            await persist_intents(session, intents)
        if snapshot.states:
            await persist_symbol_states(
                session,
                instance_id=instance_id,
                states=snapshot.states,
                version=snapshot.last_event_seq,
            )
        await persist_ownership(
            session,
            instance_id=instance_id,
            account_id=7,
            active=snapshot.ownership,
            version=snapshot.last_event_seq,
        )
        await persist_runtime_progress(
            session,
            instance_id=instance_id,
            last_event_seq=snapshot.last_event_seq,
            watermark=snapshot.watermark,
        )


async def _instance_last_bar_ts(db: Database, instance_id: str) -> datetime | None:
    async with db.session() as session:
        return (
            await session.execute(
                select(StrategyInstance.last_bar_ts).where(
                    StrategyInstance.instance_id == instance_id
                )
            )
        ).scalar_one_or_none()


async def test_ir_first_bar_flush_and_restart_roundtrip(db: Database) -> None:
    """IR：首根 bar 落库后重启，restore/flush 不再 aware/naive 混比崩溃。"""
    instance_id = "si-c5-ir"
    await _seed_instance(db, instance_id)
    signal, history = _smoke_payload()
    spec = load_live_spec(
        instance_id=instance_id,
        kind="IR",
        plan=_plan(),
        ir=_ir(),
        initial_capital=Decimal("1000000"),
    )
    runtime = create_live_runtime(spec, bars=history)
    assert isinstance(runtime, IrLiveRuntime)
    runtime.enable_live()
    runtime.seed_history(history)
    async with db.session() as session:
        empty = await load_runtime_snapshot(
            session, instance_id=instance_id, kind="IR", account_id=7
        )
    assert empty.watermark is None
    runtime.restore_snapshot(empty)
    runtime.complete_recovery()

    close_ts = signal.ts + timedelta(minutes=signal.interval_minutes)
    runtime.advance_to(close_ts)
    assert runtime.register_bar(signal) is True
    await runtime.evaluate_signal_bar(signal, "s1")
    await _flush_live_smoke(db, runtime, instance_id)
    # 写库把 naive 本地按 Asia/Shanghai 解释后存 UTC；读回再换回本地 naive，
    # 值必须与运行时水位完全一致（asyncpg 若把 naive 当 UTC 会出现 +8h）。
    assert to_local_naive(await _instance_last_bar_ts(db, instance_id)) == close_ts

    restarted = create_live_runtime(spec, bars=history)
    assert isinstance(restarted, IrLiveRuntime)
    restarted.enable_live()
    restarted.seed_history(history)
    async with db.session() as session:
        snapshot = await load_runtime_snapshot(
            session, instance_id=instance_id, kind="IR", account_id=7
        )
    assert snapshot.watermark == close_ts
    restarted.restore_snapshot(snapshot)  # C5 崩溃点 1
    await _flush_live_smoke(db, restarted, instance_id)  # C5 崩溃点 2
    assert to_local_naive(await _instance_last_bar_ts(db, instance_id)) == close_ts
    restarted.complete_recovery()

    # 重启后下一根 bar 必须能推进，不能被错误水位误判为迟到。
    next_signal = _bar("rb", 15, signal.ts + timedelta(minutes=15), "3600")
    restarted.advance_to(next_signal.ts + timedelta(minutes=15))
    assert restarted.register_bar(next_signal) is True
    assert not any(
        event.event_type == "LATE_BAR_DROPPED" for event in restarted.events
    )


async def test_code_first_bar_flush_and_restart_roundtrip(db: Database) -> None:
    """CODE：与 IR 同口径，首根 bar 落库/重启恢复不崩且水位无漂移。"""
    instance_id = "si-c5-code"
    await _seed_instance(db, instance_id)
    signal, history = _smoke_payload()
    plan = _plan()
    plan["source"] = "custom_code"
    spec = load_live_spec(
        instance_id=instance_id,
        kind="CODE",
        plan=plan,
        source_code=CODE_SMOKE,
        code_entrypoints={"s1": "S"},
        initial_capital=Decimal("1000000"),
    )
    runtime = create_live_runtime(spec, bars=history)
    assert isinstance(runtime, CodeLiveRuntime)
    runtime.enable_live()
    runtime.seed_history(history)
    async with db.session() as session:
        empty = await load_runtime_snapshot(
            session, instance_id=instance_id, kind="CODE", account_id=7
        )
    assert empty.watermark is None
    runtime.restore_snapshot(empty)
    runtime.complete_recovery()

    close_ts = signal.ts + timedelta(minutes=signal.interval_minutes)
    runtime.advance_to(close_ts)
    assert runtime.register_bar(signal) is True
    await runtime.evaluate_signal_bar(signal, "s1")
    await _flush_live_smoke(db, runtime, instance_id)
    assert to_local_naive(await _instance_last_bar_ts(db, instance_id)) == close_ts

    restarted = create_live_runtime(spec, bars=history)
    assert isinstance(restarted, CodeLiveRuntime)
    restarted.enable_live()
    restarted.seed_history(history)
    async with db.session() as session:
        snapshot = await load_runtime_snapshot(
            session, instance_id=instance_id, kind="CODE", account_id=7
        )
    assert snapshot.watermark == close_ts
    restarted.restore_snapshot(snapshot)
    await _flush_live_smoke(db, restarted, instance_id)
    assert to_local_naive(await _instance_last_bar_ts(db, instance_id)) == close_ts
    restarted.complete_recovery()

    next_signal = _bar("rb", 15, signal.ts + timedelta(minutes=15), "3600")
    restarted.advance_to(next_signal.ts + timedelta(minutes=15))
    assert restarted.register_bar(next_signal) is True
    assert not any(
        event.event_type == "LATE_BAR_DROPPED" for event in restarted.events
    )


# ---------------------------------------------------------------- C5 P0 ownership 占位
# 2026-11-18 事故：IR+CODE 同账号同品种并发开仓，订单在 ownership 落库前已
# 发到柜台，两个成交争用 uq_strategy_ownership_active，后到者无归属。
# 修复是发单前按 (account, symbol) 原子占位；以下覆盖占位互斥/保留/释放/恢复过滤。


def _reservation(
    intent_key: str,
    *,
    instance_id: str,
    account_id: int | None = 7,
    symbol: str = "ag",
    contract: str = "ag2702",
    direction: str = "LONG",
    rule_id: str = "s1",
    quantity: str = "1",
) -> OwnershipReservation:
    return OwnershipReservation(
        intent_key=intent_key,
        instance_id=instance_id,
        account_id=account_id,
        symbol=symbol,
        contract=contract,
        direction=direction,
        rule_id=rule_id,
        quantity=Decimal(quantity),
    )


async def _reserve(
    db: Database,
    key: str,
    instance_id: str,
    *,
    account_id: int | None = 7,
    symbol: str = "ag",
) -> set[str]:
    async with db.session() as session:
        return await reserve_open_ownership(
            session,
            [
                _reservation(
                    key,
                    instance_id=instance_id,
                    account_id=account_id,
                    symbol=symbol,
                )
            ],
        )


async def test_reserve_open_ownership_allows_only_one_instance(db: Database) -> None:
    """IR 先占位后，CODE 同账号同品种的发单前预检必须阻断（只一个归属/报单）。"""
    assert await _reserve(db, "key-ir", "si-ir") == set()
    assert await _reserve(db, "key-code", "si-code") == {"key-code"}

    async with db.session() as session:
        rows = list(
            (await session.execute(select(StrategyPositionOwnership))).scalars().all()
        )
    assert len(rows) == 1
    assert rows[0].instance_id == "si-ir"
    assert Decimal(rows[0].remaining_qty) == Decimal("0")
    assert Decimal(rows[0].reserved_qty) == Decimal("1")

    # 阻断必须留证据：audit + risk 各一条（后到实例可定位）。
    async with db.session() as session:
        audits = list(
            (
                await session.execute(
                    select(AuditLog).where(
                        AuditLog.action == AUDIT_OWNERSHIP_CONFLICT
                    )
                )
            )
            .scalars()
            .all()
        )
        risks = list(
            (
                await session.execute(
                    select(RiskEvent).where(
                        RiskEvent.rule == RISK_OWNERSHIP_CONFLICT
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(audits) == 1
    assert len(risks) == 1
    assert risks[0].severity == RiskSeverity.HIGH


async def test_reserve_open_ownership_is_atomic_under_concurrency(
    db: Database,
) -> None:
    """两个实例并发占位：唯一索引兜底，恰好一个成功、活动行只有一条。"""

    async def reserve(key: str, instance_id: str) -> set[str]:
        async with db.session() as session:
            return await reserve_open_ownership(
                session, [_reservation(key, instance_id=instance_id)]
            )

    results = await asyncio.gather(
        reserve("key-a", "si-a"), reserve("key-b", "si-b")
    )
    blocked = [item for item in results if item]
    assert len(blocked) == 1
    assert blocked[0] in ({"key-a"}, {"key-b"})
    async with db.session() as session:
        active = list(
            (
                await session.execute(
                    select(StrategyPositionOwnership).where(
                        StrategyPositionOwnership.released_at.is_(None)
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(active) == 1
    assert Decimal(active[0].reserved_qty) == Decimal("1")


async def test_reservation_same_instance_is_idempotent(db: Database) -> None:
    """本实例重复预检不新增行、不重复报单（数量取较大值）。"""
    assert await _reserve(db, "key-ir", "si-ir") == set()
    assert await _reserve(db, "key-ir", "si-ir") == set()
    async with db.session() as session:
        rows = list(
            (await session.execute(select(StrategyPositionOwnership))).scalars().all()
        )
    assert len(rows) == 1
    assert Decimal(rows[0].reserved_qty) == Decimal("1")


async def test_reservation_without_account_is_blocked(db: Database) -> None:
    """无绑定账号无法隔离账本，发单前必须 fail-closed 阻断。"""
    blocked = await _reserve(db, "key-no-account", "si-x", account_id=None)
    assert blocked == {"key-no-account"}
    async with db.session() as session:
        rows = list(
            (await session.execute(select(StrategyPositionOwnership))).scalars().all()
        )
    assert rows == []


async def test_reserved_ownership_kept_until_open_intent_terminal(
    db: Database,
) -> None:
    """成交前 flush（runtime 尚无 ownership）不得释放占位；intent 终态后释放。"""
    await _reserve(db, "key-open", "si-reserve")
    intent = replace(
        _pending_intent(
            rule_id="s1", intent_key="key-open", instance_id="si-reserve"
        ),
        symbol="ag",
        contract="ag2702",
        status="EXECUTING",
    )
    async with db.session() as session:
        await persist_intents(session, [intent])
        # runtime 还没有成交归属（active=[]）：占位必须保留。
        kept = await persist_ownership(
            session, instance_id="si-reserve", account_id=7, active=[]
        )
    assert kept["released"] == 0
    async with db.session() as session:
        row = (
            await session.execute(
                select(StrategyPositionOwnership).where(
                    StrategyPositionOwnership.instance_id == "si-reserve"
                )
            )
        ).scalar_one()
        assert row.released_at is None
        assert Decimal(row.reserved_qty) == Decimal("1")

    # 拒单/取消 → 活动 OPEN intent 消失，占位释放，允许下一根重新评估。
    async with db.session() as session:
        await persist_intents(
            session,
            [
                replace(
                    intent,
                    status="CANCELLED",
                    cancel_reason="REJECTED",
                )
            ],
        )
        released = await persist_ownership(
            session, instance_id="si-reserve", account_id=7, active=[]
        )
    assert released["released"] == 1
    async with db.session() as session:
        row = (
            await session.execute(
                select(StrategyPositionOwnership).where(
                    StrategyPositionOwnership.instance_id == "si-reserve"
                )
            )
        ).scalar_one()
    assert row.released_at is not None
    assert Decimal(row.reserved_qty) == Decimal("0")
    assert row.release_reason == RESERVATION_RELEASE_REASON


async def test_fill_clears_reservation_and_records_position(db: Database) -> None:
    """成交后同一行转为真实归属：remaining>0、reserved 清 0（不重复插入）。"""
    await _reserve(db, "key-open", "si-fill")
    async with db.session() as session:
        result = await persist_ownership(
            session,
            instance_id="si-fill",
            account_id=7,
            active=[
                replace(
                    _ownership_view(),
                    symbol="ag",
                    contract="ag2702",
                )
            ],
        )
    assert result == {"inserted": 0, "updated": 1, "released": 0, "skipped": 0}
    async with db.session() as session:
        rows = list(
            (
                await session.execute(
                    select(StrategyPositionOwnership).where(
                        StrategyPositionOwnership.instance_id == "si-fill"
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1
    assert Decimal(rows[0].remaining_qty) == Decimal("1")
    assert Decimal(rows[0].reserved_qty) == Decimal("0")
    assert rows[0].released_at is None


async def test_persist_ownership_conflict_is_contained(db: Database) -> None:
    """并发成交兜底：非占位路径撞活动唯一索引时不抛异常，写 P1 证据并跳过。"""
    assert await _reserve(db, "key-ir", "si-ir") == set()
    async with db.session() as session:
        result = await persist_ownership(
            session,
            instance_id="si-code",
            account_id=7,
            active=[replace(_ownership_view(), symbol="ag", contract="ag2702")],
        )
    assert result["inserted"] == 0
    assert result["skipped"] == 1
    async with db.session() as session:
        rows = list(
            (
                await session.execute(
                    select(StrategyPositionOwnership).where(
                        StrategyPositionOwnership.instance_id == "si-code"
                    )
                )
            )
            .scalars()
            .all()
        )
        risks = list(
            (
                await session.execute(
                    select(RiskEvent).where(
                        RiskEvent.rule == RISK_OWNERSHIP_CONFLICT
                    )
                )
            )
            .scalars()
            .all()
        )
    assert rows == []
    assert len(risks) == 1


async def test_runtime_snapshot_skips_unfilled_reservation(db: Database) -> None:
    """重启恢复不得把占位当成已有持仓（否则永久阻止开仓）。"""
    await _reserve(db, "key-open", "si-snapshot")
    async with db.session() as session:
        snapshot = await load_runtime_snapshot(
            session, instance_id="si-snapshot", kind="IR", account_id=7
        )
    assert snapshot.ownership == ()


async def test_bar_source_is_persisted_and_value_bounded(db: Database) -> None:
    """CTP-C：bar 来源随 intent 落库；非法值被 DB 约束拒绝。"""
    from sqlalchemy.exc import IntegrityError

    intent = replace(
        _pending_intent(rule_id="s1", intent_key="key-bar-source", instance_id="si-barsrc"),
        bar_source="tq_fallback",
    )
    async with db.session() as session:
        result = await persist_intents(session, [intent])
    assert result["inserted"] == 1

    async with db.session() as session:
        row = (
            await session.execute(
                select(StrategyOrderIntent).where(
                    StrategyOrderIntent.intent_key == "key-bar-source"
                )
            )
        ).scalar_one()
        assert row.bar_source == "tq_fallback"

    # 活动行补写来源（migration 前旧行）：只补空值，不改已有来源。
    async with db.session() as session:
        await session.execute(
            StrategyOrderIntent.__table__.update()
            .where(StrategyOrderIntent.intent_key == "key-bar-source")
            .values(bar_source=None)
        )
        await session.execute(
            StrategyOrderIntent.__table__.update()
            .where(StrategyOrderIntent.intent_key == "key-bar-source")
            .values(status="EXECUTING")
        )
    async with db.session() as session:
        await persist_intents(session, [intent])
    async with db.session() as session:
        row = (
            await session.execute(
                select(StrategyOrderIntent).where(
                    StrategyOrderIntent.intent_key == "key-bar-source"
                )
            )
        ).scalar_one()
        assert row.bar_source == "tq_fallback"

    # 已有非空来源不得被后到快照改写（只允许 NULL → 首次补写）。
    async with db.session() as session:
        await persist_intents(session, [replace(intent, bar_source="ctp")])
    async with db.session() as session:
        row = (
            await session.execute(
                select(StrategyOrderIntent).where(
                    StrategyOrderIntent.intent_key == "key-bar-source"
                )
            )
        ).scalar_one()
        assert row.bar_source == "tq_fallback"

    # 值域由 ck_strategy_intents_bar_source 兜底；非法值不得静默写入。
    bad = replace(
        _pending_intent(
            rule_id="s2",
            intent_key="key-bar-source-bad",
            instance_id="si-barsrc-bad",
        ),
        bar_source="ctpish",
    )
    with pytest.raises(IntegrityError):
        async with db.session() as session:
            await persist_intents(session, [bad])
