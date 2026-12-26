"""滚动名单 live 运行时验收 W-RU-10 / W-RU-11（运行时侧）：staging 门禁、E 首根切换、周五夜盘归周一、
exit-only/移除取消、CLOSE 放行、陈旧 gate 阻断、CODE SDK universe/instruments payload。"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

import pytest

from futures_trading.trading.application.strategy.live.strategy_live_runtime import (
    CodeLiveRuntime,
    IrLiveRuntime,
    create_live_runtime,
    load_live_spec,
)
from futures_trading.trading.domain.universe import GateState, LiveUniverse, UniverseGate
from tests.processes._universe_live_support import (
    AS_OF,
    EFFECTIVE,
    auto_code_plan,
    auto_ir_contract,
    bar,
)

pytestmark = [pytest.mark.asyncio]

D = AS_OF
E = EFFECTIVE

CODE_ALWAYS = (
    "from futures_trading.strategy_sdk import Strategy\n"
    "\n"
    "class AlwaysOpen(Strategy):\n"
    "    def on_bar(self, ctx, bar):\n"
    "        if ctx.position(bar.symbol) is None:\n"
    "            ctx.open(bar.symbol, 'LONG', lots=1)\n"
    "        else:\n"
    "            ctx.close(bar.symbol)\n"
)


def _universe(
    frames: dict[date, GateState],
    *,
    pending_status: str | None = None,
    pending_removed: tuple[str, ...] = (),
) -> LiveUniverse:
    subscribed: set[str] = set()
    for state in frames.values():
        subscribed |= set(state.active) | set(state.exit_only) | set(state.staged)
    days = sorted(frames)
    return LiveUniverse(
        gate=UniverseGate(frames),
        subscribed=tuple(sorted(subscribed)),
        current_effective_day=days[0],
        pending_effective_day=days[-1] if len(days) > 1 else None,
        pending_removed=pending_removed,
        pending_status=pending_status,
    )


def _auto_ir_runtime(universe: LiveUniverse) -> IrLiveRuntime:
    plan, ir = auto_ir_contract()
    spec = load_live_spec(instance_id="si-ir-auto", kind="IR", plan=plan, ir=ir)
    runtime = create_live_runtime(spec, bars={}, universe=universe)
    assert isinstance(runtime, IrLiveRuntime)
    runtime.enable_live()
    return runtime


def _auto_code_runtime(universe: LiveUniverse) -> CodeLiveRuntime:
    spec = load_live_spec(
        instance_id="si-code-auto",
        kind="CODE",
        plan=auto_code_plan(),
        source_code=CODE_ALWAYS,
        code_entrypoints={"demo": "AlwaysOpen"},
    )
    runtime = create_live_runtime(spec, bars={}, universe=universe)
    assert isinstance(runtime, CodeLiveRuntime)
    runtime.enable_live()
    return runtime


def _rejected(runtime: Any, event_type: str = "INTENT_REJECTED") -> list[tuple[str, str]]:
    return [
        (str(event.symbol), str(event.payload.get("error_code")))
        for event in runtime.drain_events()
        if event.event_type == event_type
    ]


async def test_ir_live_gate_staged_exit_only_then_switch_at_e_first_bar() -> None:
    frames = {
        D: GateState(active={"rb"}, exit_only={"i"}, staged={"cu"}, effective_trading_day=D),
        E: GateState(active={"rb", "cu"}, exit_only={"i"}, effective_trading_day=E),
    }
    runtime = _auto_ir_runtime(_universe(frames, pending_status="PENDING"))
    moment_d = datetime(2026, 1, 9, 14, 45)
    for symbol, price in (("i", "800"), ("cu", "70000"), ("rb", "3500")):
        signal = bar(symbol, 15, moment_d, price)
        runtime.note_bar_source(signal, "tq")
        runtime.register_bar(signal)
        await runtime.evaluate_signal_bar(signal, "s1")
    rejected = _rejected(runtime)
    assert ("i", "UNIVERSE_EXIT_ONLY") in rejected  # 已移出 → 仅平仓
    assert ("cu", "UNIVERSE_STAGED") in rejected  # 已预置未生效 → 不得开仓
    assert [intent.symbol for intent in runtime.pending_intents] == ["rb"]

    # D 执行窗口：rb 正常交出（下一根 1m 执行 bar 在 intent.execution_open_ts）。
    pending = runtime.pending_intents[0]
    exec_bar = bar("rb", 1, pending.execution_open_ts, "3501")
    runtime.register_bar(exec_bar)
    handed = runtime.execution_window(exec_bar)
    assert [intent.symbol for intent in handed] == ["rb"]

    # 周五 21:00 夜盘归下周一（E）：gate 在首根前切到 E 帧，cu 由 staged → active 可开。
    e_moment = datetime(2026, 1, 9, 21, 0)
    cu_signal = bar("cu", 15, e_moment, "71000")
    runtime.note_bar_source(cu_signal, "tq")
    runtime.register_bar(cu_signal)
    await runtime.evaluate_signal_bar(cu_signal, "s1")
    assert any(intent.symbol == "cu" and intent.status == "PENDING" for intent in runtime.pending_intents)
    # i 仍 exit-only：E 后信号仍被拒。
    runtime.drain_events()
    i_signal = bar("i", 15, e_moment, "800")
    runtime.note_bar_source(i_signal, "tq")
    runtime.register_bar(i_signal)
    await runtime.evaluate_signal_bar(i_signal, "s1")
    assert ("i", "UNIVERSE_EXIT_ONLY") in _rejected(runtime)

    # 应切换交易日但运行时未加载新名单（E 之后的下一交易日）→ SYNC_REQUIRED 阻断全部新开。
    stale = bar("rb", 15, datetime(2026, 1, 13, 9, 0), "3600")
    runtime.prepare_universe_bar(stale)
    runtime.note_bar_source(stale, "tq")
    runtime.register_bar(stale)
    await runtime.evaluate_signal_bar(stale, "s1")
    assert ("rb", "UNIVERSE_ENTRY_BLOCKED") in _rejected(runtime)
    assert runtime._universe_state is not None
    assert runtime._universe_state.reason == "UNIVERSE_SYNC_REQUIRED"
    assert runtime.universe_open_denial("rb", stale.ts) == "UNIVERSE_ENTRY_BLOCKED"


async def test_ir_live_boundary_cancels_pending_open_for_removed_symbol() -> None:
    frames = {
        D: GateState(active={"rb", "i"}, effective_trading_day=D),
        E: GateState(active={"rb"}, exit_only={"i"}, effective_trading_day=E),
    }
    runtime = _auto_ir_runtime(_universe(frames, pending_status="PENDING", pending_removed=("i",)))
    moment = datetime(2026, 1, 9, 14, 45)
    for symbol in ("i", "rb"):
        signal = bar(symbol, 15, moment, "3500")
        runtime.note_bar_source(signal, "tq")
        runtime.register_bar(signal)
        await runtime.evaluate_signal_bar(signal, "s1")
    assert {intent.symbol for intent in runtime.pending_intents} == {"i", "rb"}

    # E 首根前（周五 21:00 夜盘归 E）切帧：已移出品种 PENDING OPEN 以 gate 原因取消，未移出保留。
    e_signal = bar("rb", 15, datetime(2026, 1, 9, 21, 0), "3500")
    runtime.prepare_universe_bar(e_signal)
    statuses = {intent.symbol: intent.status for intent in runtime.intents}
    assert statuses["i"] == "CANCELLED" and statuses["rb"] == "PENDING"
    events = [event for event in runtime.drain_events() if event.event_type == "INTENT_CANCELLED"]
    assert events and events[0].payload.get("cancel_reason") == "UNIVERSE_EXIT_ONLY"

    # 释放后原地丢弃该 symbol：输入/状态移除，其他 active 不受影响。
    runtime.drop_universe_symbol("i")
    assert runtime.accepts_symbol("i") is False
    assert runtime.accepts_symbol("rb") is True
    assert all(key[0] != "i" for key in runtime._states)
    assert runtime._universe_state is not None


async def test_code_live_sdk_membership_instruments_exit_only_and_close() -> None:
    frames = {
        D: GateState(active={"rb"}, exit_only={"i"}, effective_trading_day=D),
        E: GateState(active=set(), exit_only={"rb", "i"}, effective_trading_day=E),
    }
    runtime = _auto_code_runtime(_universe(frames, pending_status="PENDING"))
    init = runtime._sandbox_init_payload()
    assert init["universe"]["active"] == ["rb"] and init["universe"]["exit_only"] == ["i"]
    assert set(init["instruments"]) == {"rb", "i"}  # 已订阅全集（active ∪ exit-only）
    assert init["symbols"] == ["i", "rb"]

    # D：rb 主动开仓（active）→ PENDING OPEN；i 为 exit-only → 信号层拒绝。
    # 用日盘 14:00 信号（下一 1m 执行 bar 仍在 D）；15:00 收盘后的下一执行时段已归 E。
    d_moment = datetime(2026, 1, 9, 14, 0)
    rb_signal = bar("rb", 15, d_moment, "3500")
    runtime.note_bar_source(rb_signal, "tq")
    runtime.register_bar(rb_signal)
    await runtime.evaluate_signal_bar(rb_signal, "demo")
    intent = runtime.pending_intents[0]
    assert intent.symbol == "rb" and intent.action == "OPEN"
    i_signal = bar("i", 15, d_moment, "800")
    runtime.note_bar_source(i_signal, "tq")
    runtime.register_bar(i_signal)
    await runtime.evaluate_signal_bar(i_signal, "demo")
    assert ("i", "UNIVERSE_EXIT_ONLY") in _rejected(runtime)

    # 执行窗口 + 成交回填 → 本实例 rb 有仓（ownership）。
    exec_bar = bar("rb", 1, intent.execution_open_ts, "3501")
    runtime.register_bar(exec_bar)
    handed = runtime.execution_window(exec_bar)
    assert [item.intent_key for item in handed] == [intent.intent_key]
    runtime.attach_order(intent.intent_key, "order-rb-1", ts=exec_bar.ts)
    filled = runtime.apply_order_fill(
        intent.intent_key, order_id="order-rb-1", cumulative=Decimal("1"), ts=exec_bar.ts, complete=True
    )
    assert filled is not None
    assert runtime.ownership_view["rb"].remaining_qty == Decimal("1")

    # E 首根（周五 21:00 夜盘归周一）：rb 变为 exit-only；有仓时 CLOSE 仍放行。
    e_moment = datetime(2026, 1, 9, 21, 0)
    rb_e = bar("rb", 15, e_moment, "3550")
    runtime.register_bar(rb_e)  # prepare_universe_bar → E 帧
    state = runtime._universe_state
    assert state is not None and state.effective_trading_day == E
    assert state.active == frozenset() and state.exit_only == frozenset({"rb", "i"})
    assert runtime.universe_open_denial("rb", rb_e.ts) == "UNIVERSE_EXIT_ONLY"
    await runtime.evaluate_signal_bar(rb_e, "demo")
    closes = [item for item in runtime.pending_intents if item.action == "CLOSE" and item.symbol == "rb"]
    assert len(closes) == 1  # exit-only 持仓的 CLOSE 信号放行

    # 每根 bar 的 worker context 带当前 universe 与已订阅 instruments（SDK 只读缓存）。
    context = runtime._worker_context("rb", "demo")
    assert context["universe"]["active"] == []
    assert context["universe"]["exit_only"] == ["i", "rb"]
    assert context["universe"]["entry_blocked"] is False
    assert set(context["instruments"]) == {"rb", "i"}
    membership = runtime.gate_membership()
    assert membership.active == frozenset() and membership.exit_only == frozenset({"rb", "i"})
    assert set(runtime.gate_instruments()) == {"rb", "i"}


async def test_code_live_boundary_cancels_pending_open_for_removed_symbol() -> None:
    frames = {
        D: GateState(active={"rb"}, effective_trading_day=D),
        E: GateState(active=set(), exit_only={"rb"}, effective_trading_day=E),
    }
    runtime = _auto_code_runtime(_universe(frames, pending_status="PENDING", pending_removed=("rb",)))
    signal = bar("rb", 15, datetime(2026, 1, 9, 14, 45), "3500")
    runtime.note_bar_source(signal, "tq")
    runtime.register_bar(signal)
    await runtime.evaluate_signal_bar(signal, "demo")
    assert runtime.pending_intents and runtime.pending_intents[0].symbol == "rb"

    # E 首根前切帧：removed 品种 PENDING OPEN 取消（唯一 gate 原因），不再开出。
    e_bar = bar("rb", 15, datetime(2026, 1, 9, 21, 0), "3550")
    runtime.prepare_universe_bar(e_bar)
    assert runtime.pending_intents == ()
    events = [event for event in runtime.drain_events() if event.event_type == "INTENT_CANCELLED"]
    assert events and events[0].payload.get("cancel_reason") == "UNIVERSE_EXIT_ONLY"
    # E 帧生效：rb 已 exit-only，不再允许开仓（即使有迟到信号）。
    runtime.note_bar_source(e_bar, "tq")
    runtime.register_bar(e_bar)
    await runtime.evaluate_signal_bar(e_bar, "demo")
    assert ("rb", "UNIVERSE_EXIT_ONLY") in _rejected(runtime)
    assert runtime.pending_intents == ()


async def test_code_live_current_frame_staged_visible_in_sdk_and_clears_at_e() -> None:
    frames = {
        D: GateState(active={"rb"}, exit_only={"i"}, staged={"cu"}, effective_trading_day=D),
        E: GateState(active={"rb", "cu"}, exit_only={"i"}, effective_trading_day=E),
    }
    runtime = _auto_code_runtime(_universe(frames, pending_status="PENDING"))
    init = runtime._sandbox_init_payload()
    assert init["universe"]["active"] == ["rb"]
    assert init["universe"]["exit_only"] == ["i"]
    assert init["universe"]["staged"] == ["cu"]
    assert set(init["symbols"]) == {"rb", "i", "cu"}
    assert {"rb", "i", "cu"} <= set(init["instruments"])
    membership = runtime.gate_membership()
    assert membership.active == frozenset({"rb"})
    assert membership.exit_only == frozenset({"i"})
    assert membership.staged == frozenset({"cu"})
    assert {"rb", "i", "cu"} <= set(runtime.gate_instruments())

    # E 首根后：staged 清空、cu 变 active，instrument 仍可解析。
    e_bar = bar("rb", 15, datetime(2026, 1, 9, 21, 0), "3500")
    runtime.prepare_universe_bar(e_bar)
    after = runtime.gate_membership()
    assert after.staged == frozenset()
    assert after.active == frozenset({"rb", "cu"})
    assert {"rb", "i", "cu"} <= set(runtime.gate_instruments())
