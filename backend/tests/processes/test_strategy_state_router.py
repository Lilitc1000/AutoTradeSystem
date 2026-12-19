"""策略详情/实例监控/事件时间线 API 契约。

覆盖：PLAN/IR/kind/runnable/preset 与规则链摘要、实例 runtime_config/universe/
status、多品种当前态、未声明阶段、事件过滤/分页、owner/admin 权限、无实例与
空数据空态。测试直接调用路由函数（项目同类风格），不绕 HTTP 栈。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from futures_trading.common.security import hash_password
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import strategies
from tests.support.strategy_db import patch_strategy_service_db

pytestmark = pytest.mark.asyncio

STRATEGY_ID = "stg-b8d-monitor"
INSTANCE_ID = "si-b8d-monitor"
EMPTY_INSTANCE_ID = "si-b8d-empty"
LEGACY_STRATEGY_ID = "stg-b8d-legacy"

PLAN: dict[str, Any] = {
    "schema_version": 1,
    "source": "form_generated",
    "universe": {"mode": "symbols", "symbols": ["rb", "i"]},
    "timeframes": {"execution": "1m", "evaluation": ["3m"]},
    "rules": [
        {
            "id": "trend",
            "name": "趋势回踩",
            "summary": "3m 收盘重回 EMA20 建仓",
            "execution": {"timeframe": "1m", "mode": "next_open"},
        },
        {
            "id": "breakout",
            "name": "突破",
            "summary": "放量突破前高建仓",
            "execution": {"timeframe": "1m", "mode": "next_open"},
        },
    ],
}

IR: dict[str, Any] = {
    "schema_version": 1,
    "universe": {"mode": "symbols", "symbols": ["rb", "i"]},
    "timeframes": {"execution": "1m", "evaluation": ["3m"]},
    "rules": [
        {
            "id": "trend",
            "symbols": ["rb"],
            "timeframes": ["3m"],
            "evaluate_on": ["3m"],
            "actions": [{"type": "OPEN", "direction": "LONG", "lots": "risk"}],
            "execution": {"mode": "next_open"},
        },
        {
            "id": "breakout",
            "symbols": None,
            "timeframes": ["3m"],
            "evaluate_on": ["3m"],
            "actions": [{"type": "CLOSE", "scope": "rule"}],
            "execution": {"mode": "next_open"},
        },
    ],
    "position_policy": {
        "ownership": "open_rule",
        "reverse": False,
        "stack": False,
        "adopt_external": False,
        "max_open_per_symbol": 1,
    },
}

RUNTIME_CONFIG = {
    "universe": {"mode": "symbols", "symbols": ["rb", "i"]},
    "evaluation_timeframes": ["3m"],
    "execution_timeframe": "1m",
    "mode": "next_open",
}

OWNER = SimpleNamespace(id=0, role="user", username="b8d-owner")
OTHER = SimpleNamespace(id=0, role="user", username="b8d-other")
ADMIN = SimpleNamespace(id=0, role="admin", username="b8d-admin")


@pytest.fixture
async def monitor_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    patch_strategy_service_db(monkeypatch, db)
    return db


async def _seed_users(db: Database) -> None:
    async with db.session() as session:
        owner = models.WebUser(username="b8d-owner", password_hash=hash_password("password8"), role="user")
        other = models.WebUser(username="b8d-other", password_hash=hash_password("password8"), role="user")
        admin = models.WebUser(username="b8d-admin", password_hash=hash_password("password8"), role="admin")
        session.add_all([owner, other, admin])
        await session.flush()
        OWNER.id, OTHER.id, ADMIN.id = int(owner.id), int(other.id), int(admin.id)


async def _seed_monitor(db: Database) -> None:
    await _seed_users(db)
    now = datetime.now(UTC)
    async with db.session() as session:
        strategy = models.Strategy(
            strategy_id=STRATEGY_ID,
            name="监控策略",
            owner_id=OWNER.id,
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
        instance = models.StrategyInstance(
            instance_id=INSTANCE_ID,
            owner_id=OWNER.id,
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
            runtime_config=RUNTIME_CONFIG,
            plan_snapshot=PLAN,
            plan_hash="a" * 64,
            plan_schema_version=1,
            ir_snapshot=IR,
            ir_schema_version=1,
            compiled_hash="b" * 64,
            last_event_seq=5,
            last_heartbeat_at=now,
            updated_at=now,
        )
        empty_instance = models.StrategyInstance(
            instance_id=EMPTY_INSTANCE_ID,
            owner_id=OWNER.id,
            strategy_pk=strategy.id,
            strategy_version_pk=version.id,
            param_version=1,
            status="STOPPED",
            subscriptions=[{"symbol": "rb", "interval": "3m"}],
            state={},
            capital_slice=Decimal("100000"),
            slice_peak=Decimal("100000"),
            daily_pnl=Decimal("0"),
            runtime_kind="IR",
            runtime_config=RUNTIME_CONFIG,
            plan_snapshot=PLAN,
            plan_hash="a" * 64,
            plan_schema_version=1,
            ir_snapshot=IR,
            ir_schema_version=1,
            compiled_hash="b" * 64,
            last_event_seq=0,
        )
        session.add_all([instance, empty_instance])
        await session.flush()

        session.add_all(
            [
                models.StrategySymbolState(
                    instance_id=INSTANCE_ID,
                    symbol="rb",
                    rule_id="trend",
                    machine_state="IN_POSITION",
                    phase="holding",
                    reason="cross_over",
                    state={},
                    last_bars={"3m": "2026-11-15T10:30:00+08:00"},
                    cooldown={},
                    data_gap=False,
                    error_state="NORMAL",
                    last_event_seq=3,
                    updated_at=now,
                ),
                models.StrategySymbolState(
                    instance_id=INSTANCE_ID,
                    symbol="i",
                    rule_id="breakout",
                    machine_state="FLAT",
                    phase="watching",
                    reason=None,
                    state={},
                    last_bars={"3m": "2026-11-15T10:30:00+08:00"},
                    cooldown={},
                    data_gap=True,
                    error_state="DATA_GAP",
                    last_event_seq=4,
                    updated_at=now,
                ),
                models.StrategyPositionOwnership(
                    instance_id=INSTANCE_ID,
                    account_id=None,
                    symbol="rb",
                    contract="rb2601",
                    direction="LONG",
                    rule_id="trend",
                    opened_qty=Decimal("2"),
                    remaining_qty=Decimal("2"),
                    acquired_at=now,
                    updated_at=now,
                ),
            ]
        )
        for seq, event_type, symbol in (
            (1, "PHASE_CHANGED", "rb"),
            (2, "PHASE_CHANGED", "i"),
            (3, "STATE_TRANSITION", "rb"),
            (4, "PHASE_CHANGED", "i"),
            (5, "RISK_REJECTED", "rb"),
        ):
            session.add(
                models.StrategyStateEvent(
                    instance_id=INSTANCE_ID,
                    seq=seq,
                    event_type=event_type,
                    severity="INFO",
                    ts=now,
                    symbol=symbol,
                    rule_id="trend",
                    timeframe="3m",
                    schema_version=1,
                    payload={"seq": seq},
                )
            )


async def _seed_legacy(db: Database) -> None:
    async with db.session() as session:
        strategy = models.Strategy(
            strategy_id=LEGACY_STRATEGY_ID,
            name="历史策略",
            owner_id=OWNER.id,
            type="USER",
            universe=["rb"],
            code="",
            params_schema={},
            current_version=1,
            status="READY",
        )
        session.add(strategy)
        await session.flush()
        session.add(
            models.StrategyVersion(
                strategy_pk=strategy.id,
                version=1,
                params={},
                code="class X: pass",
                params_schema={},
                changelog="历史版本",
            )
        )


def _detail(exc: HTTPException) -> dict[str, Any]:
    assert isinstance(exc.detail, dict)
    return exc.detail


async def test_detail_returns_plan_ir_and_rule_chain(monitor_db: Database) -> None:
    await _seed_monitor(monitor_db)

    detail = await strategies.detail(STRATEGY_ID, OWNER)

    assert detail["kind"] == "IR"
    assert detail["plan"] == PLAN
    assert detail["ir"] == IR
    assert detail["plan_source"] == "form_generated"
    assert detail["runnable"] is True
    assert detail["preset_ref"] is None
    assert [rule["id"] for rule in detail["rules"]] == ["trend", "breakout"]
    trend = detail["rules"][0]
    assert trend["name"] == "趋势回踩"
    assert trend["execution"] == {"timeframe": "1m", "mode": "next_open"}
    assert trend["evaluate_on"] == ["3m"]
    assert trend["timeframes"] == ["3m"]
    assert trend["symbols"] == ["rb"]
    assert trend["actions"] == ["OPEN"]
    assert trend["chain"] == "3m 评估 → 1m 下一根开盘执行 · 3m 收盘重回 EMA20 建仓"
    assert detail["rule_chain"] == [rule["chain"] for rule in detail["rules"]]
    assert detail["versions"][0]["rules"][1]["actions"] == ["CLOSE"]


async def test_legacy_detail_has_no_rule_chain(monitor_db: Database) -> None:
    await _seed_monitor(monitor_db)
    await _seed_legacy(monitor_db)

    detail = await strategies.detail(LEGACY_STRATEGY_ID, OWNER)

    assert detail["kind"] == "LEGACY"
    assert detail["plan"] is None
    assert detail["ir"] is None
    assert detail["runnable"] is False
    assert detail["rules"] == []
    assert detail["rule_chain"] == []
    assert detail["versions"][0]["rules"] == []


async def test_create_instance_freezes_runtime_config_and_universe(
    monitor_db: Database,
) -> None:
    await _seed_monitor(monitor_db)

    result = await strategies.new_instance(
        STRATEGY_ID,
        strategies.InstanceCreate(version=1),
        OWNER,
    )

    assert result["status"] == "STOPPED"
    assert result["runtime_config"] == RUNTIME_CONFIG
    assert result["universe"] == ["rb", "i"]
    assert result["runtime_kind"] == "IR"
    assert result["plan_source"] == "form_generated"


async def test_state_api_returns_multi_symbol_phases_and_positions(
    monitor_db: Database,
) -> None:
    await _seed_monitor(monitor_db)

    state = await strategies.instance_state(STRATEGY_ID, INSTANCE_ID, OWNER)

    assert state["source"] == "db"
    assert state["status"] == "RUNNING"
    assert state["runtime_kind"] == "IR"
    assert state["plan_source"] == "form_generated"
    assert state["last_event_seq"] == 5
    assert state["heartbeat_at"].endswith("+08:00")
    assert set(state["symbols"]) == {"rb", "i"}

    rb = state["symbols"]["rb"]
    assert rb["ownership"]["rule_id"] == "trend"
    assert rb["ownership"]["remaining_qty"] == "2"
    assert rb["position"] == {
        "contract": "rb2601",
        "direction": "LONG",
        "quantity": "2",
        "rule_id": "trend",
    }
    assert rb["rules"]["trend"]["phase"] == "holding"
    assert rb["rules"]["trend"]["reason"] == "cross_over"
    assert rb["rules"]["trend"]["machine_state"] == "IN_POSITION"
    # PLAN 有 breakout 但 rb 上尚无状态行 → 未声明，不能隐藏规则也不能伪造阶段。
    assert rb["rules"]["breakout"]["phase"] is None
    assert rb["declared"]["breakout.phase"] is False
    assert rb["updated_at"].endswith("+08:00")

    i_symbol = state["symbols"]["i"]
    assert i_symbol["ownership"] is None
    assert i_symbol["position"] is None
    assert i_symbol["rules"]["breakout"]["phase"] == "watching"
    assert i_symbol["data_gap"] is True


async def test_state_api_filters_single_symbol(monitor_db: Database) -> None:
    await _seed_monitor(monitor_db)

    state = await strategies.instance_state(STRATEGY_ID, INSTANCE_ID, OWNER, symbol="i")

    assert list(state["symbols"]) == ["i"]
    # IR 规则 trend 只声明 rb；i 上只应出现 breakout（规则级 symbols 生效）。
    assert set(state["symbols"]["i"]["rules"]) == {"breakout"}
    assert state["symbols"]["i"]["rules"]["breakout"]["phase"] == "watching"


async def test_state_api_empty_instance_marks_all_rules_undeclared(
    monitor_db: Database,
) -> None:
    await _seed_monitor(monitor_db)

    state = await strategies.instance_state(STRATEGY_ID, EMPTY_INSTANCE_ID, OWNER)

    assert set(state["symbols"]) == {"rb", "i"}
    assert set(state["symbols"]["rb"]["rules"]) == {"trend", "breakout"}
    assert set(state["symbols"]["i"]["rules"]) == {"breakout"}
    for symbol in state["symbols"].values():
        assert symbol["ownership"] is None
        assert symbol["position"] is None
        assert symbol["declared"]["breakout.reason"] is False
        assert symbol["updated_at"] is None
    assert state["symbols"]["rb"]["declared"]["trend.phase"] is False


async def test_state_api_exposes_bar_source_observability_fields(
    monitor_db: Database,
) -> None:
    """CTP-E 契约：DB 回源也返回观测字段；无值如实 null，不伪造。"""
    await _seed_monitor(monitor_db)

    state = await strategies.instance_state(STRATEGY_ID, INSTANCE_ID, OWNER)

    rb = state["symbols"]["rb"]
    assert rb["last_bar_source"] is None
    assert rb["bar_blocked_reason"] is None
    # last_bar_ts 可复用已持久化的 last_bars；没有 last_bars 时为 null。
    assert rb["last_bar_ts"] == (max(rb["last_bars"].values()) if rb["last_bars"] else None)
    for rule_id in ("trend", "breakout"):
        entry = rb["rules"][rule_id]
        assert entry["last_bar_source"] is None
        assert entry["bar_blocked_reason"] is None
        assert entry["last_bar_ts"] == (max(entry["last_bars"].values()) if entry["last_bars"] else None)
    assert rb["declared"]["trend.last_bar_source"] is False
    # bar_blocked_reason=None 是“无阻断”的明确状态，不属于未声明字段。
    assert "trend.bar_blocked_reason" not in rb["declared"]


async def test_events_api_filters_and_paginates(monitor_db: Database) -> None:
    await _seed_monitor(monitor_db)

    first = await strategies.instance_events(INSTANCE_ID, OWNER, event_type="PHASE_CHANGED", limit=1)
    assert [item["seq"] for item in first["items"]] == [1]
    assert first["has_more"] is True
    assert first["next_seq"] == 1
    assert first["items"][0]["ts"].endswith("+08:00")

    second = await strategies.instance_events(INSTANCE_ID, OWNER, event_type="PHASE_CHANGED", limit=1, since_seq=1)
    assert [item["seq"] for item in second["items"]] == [2]
    assert second["items"][0]["symbol"] == "i"
    assert second["has_more"] is True

    rb_only = await strategies.instance_events(INSTANCE_ID, OWNER, symbol="rb", limit=10)
    assert [item["seq"] for item in rb_only["items"]] == [1, 3, 5]
    assert rb_only["has_more"] is False


async def test_events_api_empty_instance_returns_empty_items(
    monitor_db: Database,
) -> None:
    await _seed_monitor(monitor_db)

    events = await strategies.instance_events(EMPTY_INSTANCE_ID, OWNER)

    assert events == {"items": [], "has_more": False, "next_seq": 0}


async def test_state_and_events_are_owner_or_admin_only(monitor_db: Database) -> None:
    await _seed_monitor(monitor_db)

    with pytest.raises(HTTPException) as state_exc:
        await strategies.instance_state(STRATEGY_ID, INSTANCE_ID, OTHER)
    assert state_exc.value.status_code == 404
    assert _detail(state_exc.value)["code"] == "STRATEGY_NOT_FOUND"

    with pytest.raises(HTTPException) as events_exc:
        await strategies.instance_events(INSTANCE_ID, OTHER)
    assert events_exc.value.status_code == 404

    # admin 按现有 owner 规则可只读他人策略。
    state = await strategies.instance_state(STRATEGY_ID, INSTANCE_ID, ADMIN)
    assert state["status"] == "RUNNING"
    events = await strategies.instance_events(INSTANCE_ID, ADMIN)
    assert len(events["items"]) == 5


async def test_instance_must_belong_to_path_strategy(monitor_db: Database) -> None:
    await _seed_monitor(monitor_db)
    await _seed_legacy(monitor_db)

    with pytest.raises(HTTPException) as excinfo:
        await strategies.instance_state(LEGACY_STRATEGY_ID, INSTANCE_ID, OWNER)
    assert excinfo.value.status_code == 404


async def test_missing_instance_and_invalid_paging_are_rejected(
    monitor_db: Database,
) -> None:
    await _seed_monitor(monitor_db)

    with pytest.raises(HTTPException) as state_exc:
        await strategies.instance_state(STRATEGY_ID, "si-missing", OWNER)
    assert state_exc.value.status_code == 404

    with pytest.raises(HTTPException) as events_exc:
        await strategies.instance_events("si-missing", OWNER)
    assert events_exc.value.status_code == 404

    with pytest.raises(HTTPException) as limit_exc:
        await strategies.instance_events(INSTANCE_ID, OWNER, limit=0)
    assert limit_exc.value.status_code == 422
    assert _detail(limit_exc.value)["code"] == "INVALID_LIMIT"

    with pytest.raises(HTTPException) as since_exc:
        await strategies.instance_events(INSTANCE_ID, OWNER, since_seq=-1)
    assert since_exc.value.status_code == 422
    assert _detail(since_exc.value)["code"] == "INVALID_SINCE_SEQ"


async def test_state_uses_runtime_config_universe_for_empty_instance(
    monitor_db: Database,
) -> None:
    """空实例仍按 runtime_config.universe 展示品种（不是只看订阅）。"""
    await _seed_monitor(monitor_db)
    async with monitor_db.session() as session:
        instance = (
            await session.execute(
                select(models.StrategyInstance).where(models.StrategyInstance.instance_id == EMPTY_INSTANCE_ID)
            )
        ).scalar_one()
        instance.runtime_config = RUNTIME_CONFIG

    state = await strategies.instance_state(STRATEGY_ID, EMPTY_INSTANCE_ID, OWNER)
    assert set(state["symbols"]) == {"rb", "i"}


async def test_resting_orders_api_lists_active_resting_only(monitor_db: Database) -> None:
    """B-02 P2c：/resting-orders 只列活动 resting 字段，不含终态/普通 NEXT_OPEN。"""
    await _seed_monitor(monitor_db)
    now = datetime(2026, 11, 15, 10, 30, tzinfo=UTC)
    async with monitor_db.session() as session:
        session.add_all(
            [
                models.StrategyOrderIntent(
                    intent_id="intent-rest-active",
                    intent_key="key-rest-active",
                    instance_id=INSTANCE_ID,
                    account_id=None,
                    rule_id="trend",
                    symbol="rb",
                    contract="rb2601",
                    action="OPEN",
                    direction="LONG",
                    quantity_mode="FIXED",
                    requested_lots=1,
                    order_kind="RESTING_LIMIT",
                    limit_price=Decimal("3490"),
                    ttl_bars=2,
                    ttl_remaining=1,
                    client_order_id="L-1",
                    status="EXECUTING",
                    order_ids="ord-rest-1",
                    bar_source="tq",
                    signal_bar_close_ts=now,
                    signal_bar_close=Decimal("3500"),
                    signal_timeframe="3m",
                    execution_timeframe="1m",
                    execution_open_ts=now,
                    created_at=now,
                    updated_at=now,
                ),
                models.StrategyOrderIntent(
                    intent_id="intent-rest-terminal",
                    intent_key="key-rest-terminal",
                    instance_id=INSTANCE_ID,
                    account_id=None,
                    rule_id="trend",
                    symbol="rb",
                    contract="rb2601",
                    action="OPEN",
                    direction="LONG",
                    quantity_mode="FIXED",
                    requested_lots=1,
                    order_kind="RESTING_LIMIT",
                    limit_price=Decimal("3480"),
                    ttl_bars=1,
                    ttl_remaining=0,
                    client_order_id="L-0",
                    status="CANCELLED",
                    cancel_reason="RESTING_TTL_EXPIRED",
                    signal_bar_close_ts=now,
                    signal_bar_close=Decimal("3500"),
                    signal_timeframe="3m",
                    execution_timeframe="1m",
                    execution_open_ts=now,
                    created_at=now,
                    updated_at=now,
                ),
                models.StrategyOrderIntent(
                    intent_id="intent-next-open",
                    intent_key="key-next-open",
                    instance_id=INSTANCE_ID,
                    account_id=None,
                    rule_id="breakout",
                    symbol="i",
                    contract="i2601",
                    action="OPEN",
                    direction="LONG",
                    quantity_mode="RISK",
                    requested_lots=None,
                    order_kind="NEXT_OPEN",
                    status="PENDING",
                    signal_bar_close_ts=now,
                    signal_bar_close=Decimal("800"),
                    signal_timeframe="3m",
                    execution_timeframe="1m",
                    execution_open_ts=now,
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )

    result = await strategies.instance_resting_orders(INSTANCE_ID, OWNER)
    assert result["instance_id"] == INSTANCE_ID
    assert result["strategy_id"] == STRATEGY_ID
    assert result["count"] == 1
    item = result["items"][0]
    assert item["client_order_id"] == "L-1"
    assert item["order_kind"] == "RESTING_LIMIT"
    assert item["status"] == "EXECUTING"
    assert item["limit_price"] == "3490"
    assert item["ttl_bars"] == 2 and item["ttl_remaining"] == 1
    assert item["order_ids"] == "ord-rest-1"
    assert item["cancel_requested_at"] is None
    assert item["created_at"].endswith("+08:00")

    assert (await strategies.instance_resting_orders(INSTANCE_ID, OWNER, symbol="i"))["count"] == 0
    with pytest.raises(HTTPException) as exc:
        await strategies.instance_resting_orders(INSTANCE_ID, OTHER)
    assert exc.value.status_code == 404
