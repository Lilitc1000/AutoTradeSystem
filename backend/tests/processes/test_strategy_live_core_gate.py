"""strategy_core：LIVE 执行前行情/交易会话门禁。"""

from __future__ import annotations

from dataclasses import replace

import pytest

from futures_trading.processes import strategy_core
from futures_trading.processes import strategy_core_gate as core_gate
from futures_trading.trading.application.strategy.live import strategy_live_code_sandbox as strategy_live_code_sandbox
from futures_trading.trading.application.strategy.live import strategy_live_flush as strategy_live_flush
from futures_trading.trading.application.strategy.live import strategy_live_runtime as strategy_live_runtime

from ._strategy_live_core_support import (
    _exec_bar,
    _GateRuntime,
    _live,
)

pytestmark = pytest.mark.asyncio


async def test_live_execution_gate_blocks_on_quote_then_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _GateRuntime()
    live = replace(_live(), environment="LIVE")
    audits: list[tuple[str, dict[str, object]]] = []

    async def fake_audit(action: str, _actor: str, detail: dict[str, object]) -> None:
        audits.append((action, detail))

    async def fake_log(*_args: object, **_kwargs: object) -> None:
        return None

    state = {"block": True}

    async def fake_quote(**_kwargs: object) -> str | None:
        return "unavailable:CTP_NO_TICK" if state["block"] else None

    async def fake_session(**_kwargs: object) -> str | None:
        return None

    monkeypatch.setattr(core_gate, "live_quote_unavailable_reason", fake_quote)
    monkeypatch.setattr(core_gate, "live_trade_session_blocked", fake_session)
    monkeypatch.setattr(core_gate, "record_audit", fake_audit)
    monkeypatch.setattr(core_gate, "log_message", fake_log)
    supervisor = strategy_core.StrategySupervisor()
    assert await supervisor._apply_live_execution_gate(runtime, live, _exec_bar())
    assert runtime.calls[-1][0] == core_gate.BLOCK_QUOTE_UNAVAILABLE
    assert audits[-1][0] == "strategy.live_feed_blocked"

    state["block"] = False
    assert await supervisor._apply_live_execution_gate(runtime, live, _exec_bar())
    assert runtime.calls[-1][0] is None
    assert audits[-1][0] == "strategy.live_feed_recovered"


async def test_live_execution_gate_blocks_on_trade_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _GateRuntime()
    live = replace(_live(), environment="LIVE")

    async def fake_quote(**_kwargs: object) -> str | None:
        return None

    async def fake_session(**_kwargs: object) -> str | None:
        return "RECONCILE_BLOCKED:QUERY_UNAVAILABLE:timeout"

    async def noop(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(core_gate, "live_quote_unavailable_reason", fake_quote)
    monkeypatch.setattr(core_gate, "live_trade_session_blocked", fake_session)
    monkeypatch.setattr(core_gate, "record_audit", noop)
    monkeypatch.setattr(core_gate, "log_message", noop)
    supervisor = strategy_core.StrategySupervisor()
    assert await supervisor._apply_live_execution_gate(runtime, live, _exec_bar())
    assert runtime.calls[-1][0] == core_gate.BLOCK_TRADE_SESSION_UNAVAILABLE


async def test_sim_execution_does_not_touch_live_gates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _GateRuntime()

    async def forbidden(**_kwargs: object) -> str | None:
        raise AssertionError("SIM 不得读取 LIVE 行情/对账门禁")

    monkeypatch.setattr(core_gate, "live_quote_unavailable_reason", forbidden)
    monkeypatch.setattr(core_gate, "live_trade_session_blocked", forbidden)
    supervisor = strategy_core.StrategySupervisor()
    assert await supervisor._apply_live_execution_gate(runtime, _live(), _exec_bar()) is False
    assert runtime.calls == []


async def test_trade_session_gate_precedes_quote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0：账号级会话不可用时优先实例级阻断，不再逐品种读行情。"""
    runtime = _GateRuntime()
    live = replace(_live(), environment="LIVE")
    quote_called: list[object] = []

    async def fake_quote(**_kwargs: object) -> str | None:
        quote_called.append(True)
        return "unavailable:CTP_NO_TICK"

    async def fake_session(**_kwargs: object) -> str | None:
        return "RECONCILE_STATUS_MISSING"

    async def noop(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(core_gate, "live_quote_unavailable_reason", fake_quote)
    monkeypatch.setattr(core_gate, "live_trade_session_blocked", fake_session)
    monkeypatch.setattr(core_gate, "record_audit", noop)
    monkeypatch.setattr(core_gate, "log_message", noop)
    supervisor = strategy_core.StrategySupervisor()
    assert await supervisor._apply_live_execution_gate(runtime, live, _exec_bar())
    assert runtime.calls[-1][0] == core_gate.BLOCK_TRADE_SESSION_UNAVAILABLE
    assert quote_called == []
    assert runtime.quote_calls == []


async def test_quote_gate_is_per_symbol_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0：单品种行情不可用只阻断该 (symbol, contract)，其它品种正常。"""
    runtime = _GateRuntime()
    live = replace(_live(), environment="LIVE")
    unavailable = {"rb"}

    async def fake_quote(*, symbol: str, **_kwargs: object) -> str | None:
        return "unavailable:CTP_NO_TICK" if symbol in unavailable else None

    async def fake_session(**_kwargs: object) -> str | None:
        return None

    async def noop(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(core_gate, "live_quote_unavailable_reason", fake_quote)
    monkeypatch.setattr(core_gate, "live_trade_session_blocked", fake_session)
    monkeypatch.setattr(core_gate, "record_audit", noop)
    monkeypatch.setattr(core_gate, "log_message", noop)
    supervisor = strategy_core.StrategySupervisor()
    assert await supervisor._apply_live_execution_gate(runtime, live, _exec_bar())
    assert runtime.quote_calls[-1] == (
        "rb",
        "rb2510",
        core_gate.BLOCK_QUOTE_UNAVAILABLE,
    )
    # 另一个品种行情正常：只清除它自己的阻断，不得复用 rb 的差异。
    cu_bar = replace(_exec_bar(), symbol="cu", contract="cu2510")
    unavailable.clear()
    await supervisor._apply_live_execution_gate(runtime, live, cu_bar)
    assert runtime.quote_calls[-1] == ("cu", "cu2510", None)
