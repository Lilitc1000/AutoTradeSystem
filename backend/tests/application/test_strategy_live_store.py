"""B8-C1：replay/sandbox 的 intent 与状态事件持久化（幂等/终态保护）。

不启动运行时 supervisor；只验证 ``strategy_order_intents`` /
``strategy_state_events`` 的落库投影。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from futures_trading.trading.application.dtos import Bar
from futures_trading.trading.application.strategy_live_runtime import (
    IrLiveRuntime,
    LiveIntent,
    create_live_runtime,
    load_live_spec,
)
from futures_trading.trading.application.strategy_live_store import (
    persist_events,
    persist_intents,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    StrategyOrderIntent,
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
    assert result == {"inserted": 1, "updated": 0, "skipped": 0}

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
    assert again == {"inserted": 0, "updated": 0, "skipped": 1}

    runtime.finalize()
    cancelled = runtime.drain_intents()
    assert cancelled and cancelled[0].status == "CANCELLED"
    async with db.session() as session:
        updated = await persist_intents(session, cancelled)
    assert updated == {"inserted": 0, "updated": 1, "skipped": 0}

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


async def test_terminal_intent_is_not_overwritten_by_active_snapshot(db: Database) -> None:
    runtime = _runtime()
    pending = runtime.drain_intents()
    runtime.finalize()
    terminal = runtime.drain_intents()
    async with db.session() as session:
        await persist_intents(session, terminal)
        # 乱序重放旧 PENDING 快照：不得把终态改回活动态。
        result = await persist_intents(session, pending)
    assert result == {"inserted": 0, "updated": 0, "skipped": 1}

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
                    select(StrategyStateEvent).where(
                        StrategyStateEvent.instance_id == "si-live-store"
                    )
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


def _pending_open(*, rule_id: str, intent_key: str) -> LiveIntent:
    """构造同 instance/symbol 下的活动 OPEN（跨 rule 冲突用）。"""
    return LiveIntent(
        intent_id=f"intent-{intent_key}",
        intent_key=intent_key,
        instance_id="si-live-unique",
        account_id=7,
        rule_id=rule_id,
        symbol="rb",
        contract="rb2510",
        action="OPEN",
        direction="LONG",
        quantity=Decimal("1"),
        quantity_mode="RISK",
        requested_lots=None,
        signal_bar_close_ts=BASE,
        signal_bar_close=Decimal("3500"),
        signal_timeframe="15m",
        execution_timeframe="1m",
        execution_open_ts=BASE + timedelta(minutes=1),
        status="PENDING",
    )


async def test_active_open_unique_index_is_cross_rule(db: Database) -> None:
    """DB 唯一索引按 (instance,symbol,action,account) 生效：跨 rule 的第二个活动
    OPEN 必须被拒绝，证明运行时跨 rule 检查是持久化安全的前置条件。
    """
    first = _pending_open(rule_id="s1", intent_key="key-s1")
    second = _pending_open(rule_id="s2", intent_key="key-s2")
    async with db.session() as session:
        assert await persist_intents(session, [first]) == {
            "inserted": 1,
            "updated": 0,
            "skipped": 0,
        }
    with pytest.raises(IntegrityError):
        async with db.session() as session:
            await persist_intents(session, [second])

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
    assert [row.rule_id for row in rows] == ["s1"]
