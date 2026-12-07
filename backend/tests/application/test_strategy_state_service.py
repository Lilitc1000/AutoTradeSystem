"""B8-D：实例状态事件与 SDK set_phase/set_reason 服务层写入契约。

B8-C 尚未接线实盘 worker；本文件只验证服务层接口本身的 fail-closed 语义：
``seq`` 按实例单调递增、phase 变化写 ``PHASE_CHANGED``、reason 只更新当前态、
事件时间统一 +08:00。不启动运行时、不触碰订单/风控。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from futures_trading.common.errors import ValidationError
from futures_trading.trading.application import (
    strategy_catalog,
    strategy_instance_batch,
    strategy_instance_lifecycle,
    strategy_instance_query,
    strategy_instance_service,
    strategy_runtime_observation,
    strategy_service,
    strategy_state_payload,
    strategy_state_service,
    strategy_version_service,
)
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database

pytestmark = pytest.mark.asyncio

STRATEGY_ID = "stg-b8d-state"
INSTANCE_ID = "si-b8d-state"

PLAN = {
    "schema_version": 1,
    "source": "form_generated",
    "universe": {"mode": "symbols", "symbols": ["rb", "i"]},
    "timeframes": {"execution": "1m", "evaluation": ["3m"]},
    "rules": [
        {
            "id": "trend",
            "name": "趋势",
            "summary": "3m 收盘价大于均线建仓",
            "execution": {"timeframe": "1m", "mode": "next_open"},
        }
    ],
}

IR = {
    "schema_version": 1,
    "universe": {"mode": "symbols", "symbols": ["rb", "i"]},
    "timeframes": {"execution": "1m", "evaluation": ["3m"]},
    "rules": [
        {
            "id": "trend",
            "symbols": None,
            "timeframes": ["3m"],
            "evaluate_on": ["3m"],
            "actions": [{"type": "OPEN", "direction": "LONG", "lots": "risk"}],
            "execution": {"mode": "next_open"},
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


@pytest.fixture
async def state_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(strategy_catalog, "database", db)
    monkeypatch.setattr(strategy_instance_batch, "database", db)
    monkeypatch.setattr(strategy_instance_query, "database", db)
    monkeypatch.setattr(strategy_instance_lifecycle, "database", db)
    monkeypatch.setattr(strategy_instance_service, "database", db)
    monkeypatch.setattr(strategy_runtime_observation, "database", db)
    monkeypatch.setattr(strategy_state_payload, "database", db)
    monkeypatch.setattr(strategy_state_service, "database", db)
    monkeypatch.setattr(strategy_version_service, "database", db)
    return db


async def _seed_instance(db: Database) -> None:
    async with db.session() as session:
        strategy = models.Strategy(
            strategy_id=STRATEGY_ID,
            name="状态服务",
            type="USER",
            universe=["rb", "i"],
            code="",
            params_schema={},
            current_version=1,
            status="READY",
        )
        session.add(strategy)
        await session.flush()
        version = models.StrategyVersion(
            strategy_pk=strategy.id,
            version=1,
            params={},
            code=None,
            params_schema={},
            changelog="IR",
            kind="IR",
            plan=PLAN,
            plan_schema_version=1,
            plan_hash="a" * 64,
            ir=IR,
            ir_schema_version=1,
            compiled_hash="b" * 64,
        )
        session.add(version)
        await session.flush()
        session.add(
            models.StrategyInstance(
                instance_id=INSTANCE_ID,
                strategy_pk=strategy.id,
                strategy_version_pk=version.id,
                param_version=1,
                status="RUNNING",
                subscriptions=[
                    {"symbol": "rb", "interval": "3m"},
                    {"symbol": "i", "interval": "3m"},
                ],
                state={},
                capital_slice=Decimal("100000"),
                slice_peak=Decimal("100000"),
                daily_pnl=Decimal("0"),
                runtime_kind="IR",
                plan_snapshot=PLAN,
                plan_hash="a" * 64,
                plan_schema_version=1,
                ir_snapshot=IR,
                ir_schema_version=1,
                compiled_hash="b" * 64,
                last_event_seq=0,
            )
        )


async def _instance_event_seq(db: Database) -> int:
    async with db.session() as session:
        instance = (
            await session.execute(
                select(models.StrategyInstance).where(
                    models.StrategyInstance.instance_id == INSTANCE_ID
                )
            )
        ).scalar_one()
        return int(instance.last_event_seq)


async def test_set_phase_writes_state_and_phase_changed_event(state_db: Database) -> None:
    await _seed_instance(state_db)

    event = await strategy_service.set_symbol_phase(
        INSTANCE_ID,
        "rb",
        "holding",
        rule_id="trend",
        reason="cross_over",
    )

    assert event["event_type"] == "PHASE_CHANGED"
    assert event["seq"] == 1
    assert event["symbol"] == "rb"
    assert event["rule_id"] == "trend"
    assert event["payload"] == {"from": None, "to": "holding", "reason": "cross_over"}
    assert event["ts"].endswith("+08:00")
    assert await _instance_event_seq(state_db) == 1

    async with state_db.session() as session:
        state = (
            await session.execute(
                select(models.StrategySymbolState).where(
                    models.StrategySymbolState.instance_id == INSTANCE_ID,
                    models.StrategySymbolState.symbol == "rb",
                    models.StrategySymbolState.rule_id == "trend",
                )
            )
        ).scalar_one()
    assert state.phase == "holding"
    assert state.reason == "cross_over"
    assert state.last_event_seq == 1


async def test_set_phase_again_increments_seq_and_records_previous(
    state_db: Database,
) -> None:
    await _seed_instance(state_db)
    await strategy_service.set_symbol_phase(
        INSTANCE_ID, "rb", "watching", rule_id="trend"
    )
    event = await strategy_service.set_symbol_phase(
        INSTANCE_ID, "rb", "holding", rule_id="trend"
    )

    assert event["seq"] == 2
    assert event["payload"]["from"] == "watching"
    assert event["payload"]["to"] == "holding"
    assert await _instance_event_seq(state_db) == 2


async def test_set_reason_updates_state_without_event(state_db: Database) -> None:
    await _seed_instance(state_db)

    result = await strategy_service.set_symbol_reason(
        INSTANCE_ID, "i", "等待放量", rule_id="trend"
    )

    assert result["reason"] == "等待放量"
    assert result["updated_at"].endswith("+08:00")
    async with state_db.session() as session:
        count = (
            await session.execute(select(func.count()).select_from(models.StrategyStateEvent))
        ).scalar_one()
        state = (
            await session.execute(
                select(models.StrategySymbolState).where(
                    models.StrategySymbolState.instance_id == INSTANCE_ID,
                    models.StrategySymbolState.symbol == "i",
                )
            )
        ).scalar_one()
    assert count == 0
    assert state.reason == "等待放量"
    assert state.phase is None
    assert await _instance_event_seq(state_db) == 0


async def test_set_phase_requires_rule_id(state_db: Database) -> None:
    await _seed_instance(state_db)
    with pytest.raises(ValidationError, match="rule_id"):
        await strategy_service.set_symbol_phase(INSTANCE_ID, "rb", "holding", rule_id="")


async def test_append_state_event_normalizes_naive_ts_to_local_offset(
    state_db: Database,
) -> None:
    await _seed_instance(state_db)
    event = await strategy_service.append_state_event(
        INSTANCE_ID,
        "state_transition",
        symbol="rb",
        rule_id="trend",
        ts=datetime(2026, 11, 15, 10, 30),
        payload={"from": "FLAT", "to": "IN_POSITION"},
    )

    assert event["event_type"] == "STATE_TRANSITION"
    assert event["ts"] == "2026-11-15T10:30:00+08:00"
    assert event["schema_version"] == 1


async def test_append_state_event_rejects_bad_severity_and_payload(
    state_db: Database,
) -> None:
    await _seed_instance(state_db)
    with pytest.raises(ValidationError, match="severity"):
        await strategy_service.append_state_event(
            INSTANCE_ID, "RISK_REJECTED", severity="FATAL"
        )
    with pytest.raises(ValidationError, match="payload"):
        await strategy_service.append_state_event(
            INSTANCE_ID, "RISK_REJECTED", payload=["not", "object"]  # type: ignore[arg-type]
        )


async def test_append_state_event_unknown_instance_fails_closed(state_db: Database) -> None:
    with pytest.raises(ValidationError, match="不存在"):
        await strategy_service.append_state_event("si-missing", "PHASE_CHANGED")
    async with state_db.session() as session:
        count = (
            await session.execute(select(func.count()).select_from(models.StrategyStateEvent))
        ).scalar_one()
    assert count == 0
