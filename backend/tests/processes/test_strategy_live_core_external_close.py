"""strategy_core：外部成交/撤单/错误事件对 ownership 的收敛。"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest

from futures_trading.common.risk_severity import RiskSeverity
from futures_trading.processes import strategy_core
from futures_trading.processes import strategy_core_orders as core_orders
from futures_trading.trading.application.strategy.live import strategy_live_code_sandbox as strategy_live_code_sandbox
from futures_trading.trading.application.strategy.live import strategy_live_flush as strategy_live_flush
from futures_trading.trading.application.strategy.live import strategy_live_runtime as strategy_live_runtime
from futures_trading.trading.application.strategy.live.strategy_live_service import LiveInstance

from ._strategy_live_core_support import (
    _close_intent,
    _FakeRuntime,
    _live,
    _OrderBus,
    _owned_ir_runtime,
)

pytestmark = pytest.mark.asyncio



async def test_external_close_fill_releases_ownership_for_unknown_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R-23.4：手动平仓成交未登记 order_id → 归属 1→0 并写 FLAT 事件。"""
    runtime = _owned_ir_runtime()
    bus = _OrderBus(
        [
            (
                "trade.fill",
                {
                    "instance_id": "manual",
                    "account_id": 7,
                    "order_id": "manual-close-1",
                    "symbol": "rb",
                    "contract": "rb2510",
                    "direction": "LONG",
                    "offset": "CLOSE",
                    "quantity": "1",
                    "status": "FILLED",
                    "filled_quantity": "1",
                },
            )
        ]
    )
    flushes: list[str] = []

    async def fake_flush(_runtime: object, _live_instance: LiveInstance) -> None:
        flushes.append("flush")

    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    await supervisor._consume_live_order_status(runtime, _live(), bus)
    assert runtime.ownership_view == {}
    assert len(runtime.released_ownership) == 1
    released = [event for event in runtime.events if event.event_type == "OWNERSHIP_RELEASED"]
    assert released and released[-1].payload["release_reason"] == "FLAT"
    assert released[-1].payload["external"] is True
    assert released[-1].payload["order_id"] == "manual-close-1"
    assert flushes == ["flush"]

async def test_external_open_fill_does_not_acquire_ownership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R-23.4：未登记 order_id 的外部开仓不接管 ownership、不制造事件。"""
    runtime = _owned_ir_runtime()
    bus = _OrderBus(
        [
            (
                "trade.fill",
                {
                    "instance_id": "manual",
                    "order_id": "manual-open-1",
                    "symbol": "rb",
                    "contract": "rb2510",
                    "direction": "LONG",
                    "offset": "OPEN",
                    "quantity": "1",
                    "status": "FILLED",
                    "filled_quantity": "1",
                },
            )
        ]
    )
    flushes: list[str] = []

    async def fake_flush(_runtime: object, _live_instance: LiveInstance) -> None:
        flushes.append("flush")

    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    await supervisor._consume_live_order_status(runtime, _live(), bus)
    assert runtime.ownership_view["rb"].remaining_qty == Decimal("1")
    assert runtime.released_ownership == ()
    assert not any(event.event_type == "OWNERSHIP_RELEASED" for event in runtime.events)
    assert flushes == []

async def test_external_close_fill_ignores_other_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """手动平仓成交的 account_id 与本实例不一致时不得扣本实例归属。"""
    runtime = _owned_ir_runtime()
    bus = _OrderBus(
        [
            (
                "trade.fill",
                {
                    "instance_id": "manual",
                    "account_id": 8,
                    "order_id": "manual-close-2",
                    "symbol": "rb",
                    "contract": "rb2510",
                    "direction": "LONG",
                    "offset": "CLOSE",
                    "quantity": "1",
                    "status": "FILLED",
                    "filled_quantity": "1",
                },
            )
        ]
    )
    flushes: list[str] = []
    audited: list[tuple[str, dict[str, object]]] = []
    risked: list[tuple[str, str, str, dict[str, object]]] = []

    async def fake_flush(_runtime: object, _live_instance: LiveInstance) -> None:
        flushes.append("flush")

    async def fake_audit(action: str, _actor: str, detail: dict[str, object]) -> None:
        audited.append((action, detail))

    async def fake_risk(rule: str, severity: str, instance_id: str | None, detail: dict[str, object]) -> None:
        risked.append((rule, severity, instance_id or "", detail))

    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    monkeypatch.setattr(core_orders, "record_audit", fake_audit)
    monkeypatch.setattr(core_orders, "record_risk_event", fake_risk)
    await supervisor._consume_live_order_status(runtime, _live(), bus)
    assert runtime.ownership_view["rb"].remaining_qty == Decimal("1")
    assert runtime.released_ownership == ()
    assert flushes == []
    assert audited and audited[0][0] == "strategy.external_close_rejected"
    assert audited[0][1]["reason"] == "ACCOUNT_MISMATCH"
    assert risked and risked[0][0] == "EXTERNAL_CLOSE_ACCOUNT_MISMATCH"
    assert risked[0][1] == RiskSeverity.HIGH

async def test_external_close_without_account_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """account_id 缺失时拒绝外部释放，写审计/风险且不 flush。"""
    runtime = _owned_ir_runtime()
    bus = _OrderBus(
        [
            (
                "trade.fill",
                {
                    "instance_id": "manual",
                    "order_id": "manual-close-3",
                    "symbol": "rb",
                    "contract": "rb2510",
                    "direction": "LONG",
                    "offset": "CLOSE",
                    "quantity": "1",
                    "status": "FILLED",
                    "filled_quantity": "1",
                },
            )
        ]
    )
    flushes: list[str] = []
    audited: list[tuple[str, dict[str, object]]] = []
    risked: list[tuple[str, str, str, dict[str, object]]] = []

    async def fake_flush(_runtime: object, _live_instance: LiveInstance) -> None:
        flushes.append("flush")

    async def fake_audit(action: str, _actor: str, detail: dict[str, object]) -> None:
        audited.append((action, detail))

    async def fake_risk(rule: str, severity: str, instance_id: str | None, detail: dict[str, object]) -> None:
        risked.append((rule, severity, instance_id or "", detail))

    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    monkeypatch.setattr(core_orders, "record_audit", fake_audit)
    monkeypatch.setattr(core_orders, "record_risk_event", fake_risk)
    await supervisor._consume_live_order_status(runtime, _live(), bus)
    assert runtime.ownership_view["rb"].remaining_qty == Decimal("1")
    assert runtime.released_ownership == ()
    assert flushes == []
    assert audited and audited[0][0] == "strategy.external_close_rejected"
    assert audited[0][1]["reason"] == "ACCOUNT_MISSING"
    assert audited[0][1]["actual_account_id"] is None
    assert risked and risked[0][0] == "EXTERNAL_CLOSE_ACCOUNT_MISSING"

async def test_external_close_without_symbol_derives_from_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无 symbol 时从 contract 去数字派生品种（RB2701→rb），不直接用合约。"""
    runtime = _owned_ir_runtime()
    bus = _OrderBus(
        [
            (
                "trade.fill",
                {
                    "instance_id": "manual",
                    "account_id": 7,
                    "order_id": "manual-close-4",
                    "contract": "RB2701",
                    "direction": "LONG",
                    "offset": "CLOSE",
                    "quantity": "1",
                    "status": "FILLED",
                    "filled_quantity": "1",
                },
            )
        ]
    )

    async def fake_flush(_runtime: object, _live_instance: LiveInstance) -> None:
        return None

    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    await supervisor._consume_live_order_status(runtime, _live(), bus)
    assert runtime.ownership_view == {}
    assert len(runtime.released_ownership) == 1

async def test_external_close_duplicate_fill_is_not_applied_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重复同 trade.fill 不重复扣减归属。"""
    runtime = _owned_ir_runtime()
    fill = {
        "instance_id": "manual",
        "account_id": 7,
        "order_id": "manual-close-5",
        "symbol": "rb",
        "contract": "rb2510",
        "direction": "LONG",
        "offset": "CLOSE",
        "quantity": "0.4",
        "status": "PARTIAL",
        "filled_quantity": "0.4",
        "trade_id": "trade-dup",
    }
    bus = _OrderBus([("trade.fill", fill), ("trade.fill", dict(fill))])
    flushes: list[str] = []

    async def fake_flush(_runtime: object, _live_instance: LiveInstance) -> None:
        flushes.append("flush")

    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    await supervisor._consume_live_order_status(runtime, _live(), bus)
    assert runtime.ownership_view["rb"].remaining_qty == Decimal("0.6")
    assert flushes == ["flush"]

async def test_external_close_cumulative_fill_only_applies_delta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """累计成交 0.4→1 只应用 0.6 增量，不重复扣。"""
    runtime = _owned_ir_runtime()
    bus = _OrderBus(
        [
            (
                "trade.fill",
                {
                    "instance_id": "manual",
                    "account_id": 7,
                    "order_id": "manual-close-6",
                    "symbol": "rb",
                    "contract": "rb2510",
                    "direction": "LONG",
                    "offset": "CLOSE",
                    "quantity": "0.4",
                    "status": "PARTIAL",
                    "filled_quantity": "0.4",
                    "trade_id": "trade-1",
                },
            ),
            (
                "trade.fill",
                {
                    "instance_id": "manual",
                    "account_id": 7,
                    "order_id": "manual-close-6",
                    "symbol": "rb",
                    "contract": "rb2510",
                    "direction": "LONG",
                    "offset": "CLOSE",
                    "quantity": "0.6",
                    "status": "FILLED",
                    "filled_quantity": "1",
                    "trade_id": "trade-2",
                },
            ),
        ]
    )
    flushes: list[str] = []

    async def fake_flush(_runtime: object, _live_instance: LiveInstance) -> None:
        flushes.append("flush")

    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    await supervisor._consume_live_order_status(runtime, _live(), bus)
    assert runtime.ownership_view == {}
    assert len(runtime.released_ownership) == 1
    released = [event for event in runtime.events if event.event_type == "OWNERSHIP_RELEASED"]
    assert released[-1].payload["quantity"] == "0.6"
    assert released[-1].payload["remaining_before"] == "0.6"
    assert flushes == ["flush", "flush"]

async def test_external_partial_close_emits_reduced_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """部分外部平仓写 OWNERSHIP_REDUCED，seq/version 前进且可观测。"""
    runtime = _owned_ir_runtime()
    bus = _OrderBus(
        [
            (
                "trade.fill",
                {
                    "instance_id": "manual",
                    "account_id": 7,
                    "order_id": "manual-close-7",
                    "symbol": "rb",
                    "contract": "rb2510",
                    "direction": "LONG",
                    "offset": "CLOSE",
                    "quantity": "0.4",
                    "status": "PARTIAL",
                    "filled_quantity": "0.4",
                    "trade_id": "trade-partial",
                },
            )
        ]
    )
    events_before = len(runtime.events)

    async def fake_flush(_runtime: object, _live_instance: LiveInstance) -> None:
        return None

    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    await supervisor._consume_live_order_status(runtime, _live(), bus)
    assert runtime.ownership_view["rb"].remaining_qty == Decimal("0.6")
    events = runtime.events[events_before:]
    reduced = [event for event in events if event.event_type == "OWNERSHIP_REDUCED"]
    assert len(reduced) == 1
    assert reduced[0].payload["remaining_after"] == "0.6"
    assert not any(event.event_type == "OWNERSHIP_RELEASED" for event in events)

async def test_cancel_status_without_instance_id_matches_by_order_id() -> None:
    """撤单回执不带 instance_id/signal_id，仍能按 order_id 收敛 intent。"""
    runtime = _FakeRuntime()
    runtime.order_map["si-live-loop-order-1"] = "key-open-1"
    supervisor = strategy_core.StrategySupervisor()
    changed = supervisor._apply_order_status(
        runtime,
        _live(),
        {"order_id": "si-live-loop-order-1", "status": "CANCELLED"},
        datetime(2026, 1, 5, 9, 20),
    )
    assert changed is True
    assert runtime.terminals == [("key-open-1", "CANCELLED", "si-live-loop-order-1")]

async def test_status_without_order_id_does_not_accumulate() -> None:
    """C2：无 order_id 的 FILLED/PARTIAL 不得按 intent 回填成交。"""
    runtime = _FakeRuntime()
    runtime.intents = [_close_intent()]
    supervisor = strategy_core.StrategySupervisor()
    changed = supervisor._apply_order_status(
        runtime,
        _live(),
        {
            "instance_id": "si-live-loop",
            "order_id": "",
            "signal_id": "intent-close-1",
            "status": "PARTIAL",
            "filled": "1",
        },
        datetime(2026, 1, 5, 9, 20),
    )
    assert changed is True
    assert runtime.order_fills == []
    assert runtime.terminals == [("key-close-1", "PARTIAL", "")]

async def test_error_with_order_id_marks_only_leg_terminal() -> None:
    """C2-P0：ERROR 带 order_id 只标记该腿，不直接终结整个 intent。"""
    runtime = _FakeRuntime()
    runtime.order_map["si-live-loop-leg-1"] = "key-close-1"
    supervisor = strategy_core.StrategySupervisor()
    changed = supervisor._apply_order_status(
        runtime,
        _live(),
        {
            "instance_id": "si-live-loop",
            "order_id": "si-live-loop-leg-1",
            "signal_id": "intent-close-1",
            "status": "ERROR",
            "msg": "平仓数量超限",
        },
        datetime(2026, 1, 5, 9, 20),
    )
    assert changed is True
    # 只记录该订单腿终态，不得调用 apply_execution_reject 终结整个 intent。
    assert runtime.rejects == []
    assert runtime.terminals == [("key-close-1", "REJECTED", "si-live-loop-leg-1")]
    assert runtime.order_fills == []

async def test_error_without_order_id_is_not_intent_reject() -> None:
    """C2-P0：无 order_id 的 ERROR 不累计、不终结；只交给 runtime 标 UNKNOWN。"""
    runtime = _FakeRuntime()
    runtime.intents = [_close_intent()]
    supervisor = strategy_core.StrategySupervisor()
    changed = supervisor._apply_order_status(
        runtime,
        _live(),
        {
            "instance_id": "si-live-loop",
            "order_id": "",
            "signal_id": "intent-close-1",
            "status": "ERROR",
            "msg": "CTP 报错且无 OrderRef",
        },
        datetime(2026, 1, 5, 9, 20),
    )
    assert changed is True
    # 不得 apply_execution_reject，也不得按 intent 累计任何成交。
    assert runtime.rejects == []
    assert runtime.order_fills == []
    assert runtime.terminals == [("key-close-1", "REJECTED", "")]
