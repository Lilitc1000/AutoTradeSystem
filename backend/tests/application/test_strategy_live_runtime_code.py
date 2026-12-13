"""CODE 运行时：回放、开仓保护与沙箱事件。"""

from __future__ import annotations

import shutil
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from futures_trading.common.market_data_dto import Bar
from futures_trading.platform.sandbox import SandboxError, SandboxUnavailable
from futures_trading.strategy_sdk import SdkPrivateAccessError
from futures_trading.trading.application.roll import RollEvent
from futures_trading.trading.application.strategy.live import strategy_live_code_sandbox as strategy_live_code_sandbox
from futures_trading.trading.application.strategy.live import strategy_live_runtime as strategy_live_runtime
from futures_trading.trading.application.strategy.live.strategy_live_runtime import (
    CodeLiveRuntime,
    create_live_runtime,
)
from tests.application._strategy_live_runtime_support import (
    _bar,
    _code_runtime,
    _exec_bars,
    _FakeSandbox,
    _plan,
    _spec,
)
from tests.application._strategy_live_runtime_support import (
    _inject_ir_cost_model as _inject_ir_cost_model,
)

# C5：live 运行时内部统一 naive 北京本地时间（容器 TZ=Asia/Shanghai）；测试
# 按同一口径构造，避免 aware 时间掩盖生产链路的口径不一致。
BASE = datetime(2026, 1, 5, 9, 0)


class TestCodeReplay:
    CODE = (
        "from futures_trading.strategy_sdk import Strategy\n"
        "\n"
        "class S(Strategy):\n"
        "    def on_bar(self, ctx, bar):\n"
        "        if ctx.position(bar.symbol) is None:\n"
        '            ctx.open(bar.symbol, "LONG", lots=1)\n'
        "        else:\n"
        "            ctx.close(bar.symbol)\n"
    )

    def _runtime(
        self,
        *,
        bars: dict[tuple[str, str], list[Bar]],
        plan: dict[str, Any] | None = None,
        source_code: str | None = None,
        entrypoints: dict[str, str] | None = None,
    ) -> CodeLiveRuntime:
        spec = _spec(
            plan=plan or _plan(source="custom_code"),
            kind="CODE",
            source_code=source_code or self.CODE,
            entrypoints=entrypoints or {"s1": "S"},
        )
        runtime = create_live_runtime(spec, bars=bars)
        assert isinstance(runtime, CodeLiveRuntime)
        return runtime

    def test_1m_to_1m_replay_uses_immediate_next_bar(self) -> None:
        """C5 P0：1m→1m 的 next_open 必须是 bar.ts+1m，不得跳一根。"""
        runtime = self._runtime(
            bars={("rb", "1m"): _exec_bars(count=5)},
            plan=_plan(source="custom_code", evaluation=["1m"]),
        )
        result = runtime.replay()
        opens = [intent for intent in result.intents if intent.action == "OPEN"]
        assert opens
        # 第一笔信号 bar 9:00 的执行窗口必须是 9:01，而不是跳一根的 9:02。
        assert opens[0].execution_open_ts == BASE + timedelta(minutes=1)
        # replay 的 9:01 执行事件必须命中该窗口（handed 后才会是 MISSED，
        # 若窗口被算成 9:02 则 9:01 不会 hand）。
        assert opens[0].cancel_reason == "EXECUTION_WINDOW_MISSED"
        # 旧 PENDING 存活期间的新信号只能阻断，不得 SUPERSEDE。
        assert not any(event.event_type == "INTENT_SUPERSEDED" for event in result.events)
        blocked = [event for event in result.events if event.event_type == "POSITION_HELD_BLOCKED"]
        assert blocked
        assert blocked[0].payload["owner_status"] == "PENDING"

    def test_same_rule_pending_open_is_not_superseded_by_new_signal(self) -> None:
        """C5 P0：同 rule 已有 PENDING OPEN 时新信号只阻断，不 SUPERSEDE。"""
        runtime = self._runtime(
            bars={("rb", "1m"): _exec_bars(count=5)},
            plan=_plan(source="custom_code", evaluation=["1m"]),
        )
        first = _bar("rb", 1, BASE, "3500")
        second = _bar("rb", 1, BASE + timedelta(minutes=1), "3501")
        runtime.register_bar(first)
        runtime.on_signal_bar(first, "s1")
        pending = runtime.pending_intents[0]
        assert pending.execution_open_ts == BASE + timedelta(minutes=1)

        runtime.register_bar(second)
        runtime.on_signal_bar(second, "s1")
        assert len([item for item in runtime.intents if item.action == "OPEN"]) == 1
        assert runtime.intents[0].status == "PENDING"
        assert runtime.intents[0].intent_key == pending.intent_key
        assert runtime.intents[0].execution_open_ts == BASE + timedelta(minutes=1)
        assert not any(event.event_type == "INTENT_SUPERSEDED" for event in runtime.events)
        blocked = [event for event in runtime.events if event.event_type == "POSITION_HELD_BLOCKED"]
        assert blocked
        assert blocked[-1].payload["owner_status"] == "PENDING"
        assert blocked[-1].payload["owner_intent_key"] == pending.intent_key

    def test_code_signal_creates_intent_and_dedups(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = _exec_bars(count=30)
        runtime = self._runtime(bars={("rb", "15m"): [signal], ("rb", "1m"): execution})
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        runtime.on_signal_bar(signal, "s1")
        assert len(runtime.intents) == 1
        intent = runtime.intents[0]
        assert intent.action == "OPEN"
        assert intent.status == "PENDING"
        assert intent.signal_bar_close == Decimal("3500")

    def test_missing_contract_rejects_instead_of_9999(self) -> None:
        """C2：CODE live 空 contract 不回退 9999，直接 fail-closed 告警。"""
        from dataclasses import replace

        signal = replace(_bar("rb", 15, BASE, "3500"), contract="")
        runtime = self._runtime(bars={("rb", "15m"): [signal], ("rb", "1m"): _exec_bars(count=30)})
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        assert runtime.intents == ()
        assert any(
            event.event_type == "INTENT_REJECTED" and event.payload.get("error_code") == "CONTRACT_MISSING"
            for event in runtime.events
        )

    def test_code_intent_window_expires_without_executor(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = _exec_bars(count=30)
        runtime = self._runtime(bars={("rb", "15m"): [signal], ("rb", "1m"): execution})
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        intent = runtime.pending_intents[0]
        executable = runtime.on_execution_bar(execution[16])
        assert [item.intent_key for item in executable] == [intent.intent_key]
        runtime.advance_to(execution[17].ts + timedelta(minutes=1))
        assert runtime.intents[0].status == "CANCELLED"
        assert runtime.intents[0].cancel_reason == "EXECUTION_WINDOW_MISSED"

    def test_code_sandbox_fill_acquires_and_releases_ownership(self) -> None:
        first_signal = _bar("rb", 15, BASE, "3500")
        second_signal = _bar("rb", 15, BASE + timedelta(minutes=15), "3600")
        execution = _exec_bars(count=60)
        runtime = self._runtime(bars={("rb", "15m"): [first_signal, second_signal], ("rb", "1m"): execution})
        runtime.register_bar(first_signal)
        runtime.on_signal_bar(first_signal, "s1")
        open_intent = runtime.pending_intents[0]
        runtime.apply_fill(open_intent.intent_key, ts=execution[16].ts)
        assert runtime.ownership_view["rb"].rule_id == "s1"

        runtime.register_bar(second_signal)
        runtime.on_signal_bar(second_signal, "s1")
        close_intent = runtime.pending_intents[0]
        assert close_intent.action == "CLOSE"
        runtime.apply_fill(close_intent.intent_key, ts=execution[31].ts)
        assert runtime.ownership_view == {}

    def test_code_roll_over_close_keeps_owned_contract(self) -> None:
        """R-23.4：CODE 换月后的 CLOSE 同样按 ownership 合约报单。"""
        roll = RollEvent(
            symbol="rb",
            ts=BASE + timedelta(minutes=2),
            old_contract="rb2510",
            new_contract="rb2601",
            old_price=Decimal("3600"),
            new_price=Decimal("2900"),
            source="l7_l8",
            verified=True,
        )
        bars = [
            _bar("rb", 1, BASE, "3600", contract=roll.old_contract),
            _bar("rb", 1, BASE + timedelta(minutes=1), "3600", contract=roll.old_contract),
            _bar("rb", 1, BASE + timedelta(minutes=2), "2900", contract=roll.new_contract),
            _bar("rb", 1, BASE + timedelta(minutes=3), "2900", contract=roll.new_contract),
        ]
        runtime = self._runtime(
            bars={("rb", "1m"): bars},
            plan=_plan(source="custom_code", evaluation=["1m"]),
        )
        runtime.register_bar(bars[0])
        runtime.on_signal_bar(bars[0], "s1")
        open_intent = runtime.pending_intents[0]
        assert open_intent.contract == roll.old_contract
        runtime.apply_fill(open_intent.intent_key, ts=bars[1].ts)
        assert runtime.ownership_view["rb"].contract == roll.old_contract

        runtime.register_bar(bars[2])
        runtime.on_signal_bar(bars[2], "s1")
        close_intent = runtime.pending_intents[0]
        assert close_intent.action == "CLOSE"
        assert close_intent.contract == roll.old_contract

    def test_code_replay_is_deterministic(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = _exec_bars(count=30)
        runtime = self._runtime(bars={("rb", "15m"): [signal], ("rb", "1m"): execution})
        result = runtime.replay()
        assert result.runtime_kind == "CODE"
        assert result.bars_processed > 0
        assert len(result.intents) == 1
        assert result.intents[0].status == "CANCELLED"

    MULTI_RULE_CODE = (
        "from futures_trading.strategy_sdk import Strategy\n"
        "\n"
        "class S1(Strategy):\n"
        "    def on_bar(self, ctx, bar):\n"
        '        ctx.open(bar.symbol, "LONG", lots=1)\n'
        "\n"
        "class S2(Strategy):\n"
        "    def on_bar(self, ctx, bar):\n"
        '        ctx.open(bar.symbol, "LONG", lots=1)\n'
    )

    def _multi_rule_runtime(self, *, bars: dict[tuple[str, str], list[Bar]]) -> CodeLiveRuntime:
        spec = _spec(
            plan=_plan(rule_ids=["s1", "s2"], source="custom_code"),
            kind="CODE",
            source_code=self.MULTI_RULE_CODE,
            entrypoints={"s1": "S1", "s2": "S2"},
        )
        runtime = create_live_runtime(spec, bars=bars)
        assert isinstance(runtime, CodeLiveRuntime)
        return runtime

    def test_two_rules_same_symbol_keep_only_one_active_open(self) -> None:
        """跨 rule 同 symbol：第二个 rule 的 OPEN 被 blocked，不产生第二笔 intent。"""
        signal = _bar("rb", 15, BASE, "3500")
        runtime = self._multi_rule_runtime(bars={("rb", "15m"): [signal], ("rb", "1m"): _exec_bars(count=30)})
        result = runtime.replay()
        opens = [intent for intent in result.intents if intent.action == "OPEN"]
        assert len(opens) == 1
        assert opens[0].rule_id == "s1"
        assert {intent.rule_id for intent in result.intents} == {"s1"}
        blocked = [event for event in result.events if event.event_type == "POSITION_HELD_BLOCKED"]
        assert len(blocked) == 1
        assert blocked[0].rule_id == "s2"
        assert blocked[0].payload["owner_rule"] == "s1"
        assert blocked[0].payload["owner_intent_key"] == opens[0].intent_key

    def test_second_close_signal_is_blocked_while_close_in_flight(self) -> None:
        """CODE：CLOSE 处于 PENDING/EXECUTING/UNKNOWN 时不得再建 CLOSE。"""
        first = _bar("rb", 15, BASE, "3500")
        second = _bar("rb", 15, BASE + timedelta(minutes=15), "3600")
        third = _bar("rb", 15, BASE + timedelta(minutes=30), "3700")
        execution = _exec_bars(count=90)
        runtime = self._runtime(
            bars={
                ("rb", "15m"): [first, second, third],
                ("rb", "1m"): execution,
            }
        )
        runtime.register_bar(first)
        runtime.on_signal_bar(first, "s1")
        open_intent = runtime.pending_intents[0]
        runtime.apply_fill(open_intent.intent_key, ts=execution[16].ts)

        runtime.register_bar(second)
        runtime.on_signal_bar(second, "s1")
        close_intent = runtime.pending_intents[0]
        assert close_intent.action == "CLOSE"

        runtime.register_bar(third)
        runtime.on_signal_bar(third, "s1")
        closes = [intent for intent in runtime.intents if intent.action == "CLOSE"]
        assert len(closes) == 1
        assert closes[0].intent_key == close_intent.intent_key
        blocked = [event for event in runtime.events if event.event_type == "CLOSE_IN_FLIGHT"]
        assert blocked
        assert blocked[-1].payload["owner_intent_key"] == close_intent.intent_key


class TestCodeOpenLotsAndProtection:
    """C3 review P0：CODE ``ctx.open`` 的 lots/stop/take 必须全链路透传。"""

    RISK_CODE = (
        "from futures_trading.strategy_sdk import Strategy\n"
        "\n"
        "class S(Strategy):\n"
        "    def on_bar(self, ctx, bar):\n"
        "        if ctx.position(bar.symbol) is None:\n"
        '            ctx.open(bar.symbol, "LONG", stop_loss=3400, take_profit=3600, reason="risk")\n'
    )

    def _runtime(self, code: str) -> CodeLiveRuntime:
        signal = _bar("rb", 15, BASE, "3500")
        spec = _spec(
            plan=_plan(source="custom_code"),
            kind="CODE",
            source_code=code,
            entrypoints={"s1": "S"},
        )
        runtime = create_live_runtime(
            spec,
            bars={
                ("rb", "15m"): [signal],
                ("rb", "1m"): _exec_bars(count=30),
            },
        )
        assert isinstance(runtime, CodeLiveRuntime)
        return runtime

    def test_risk_lots_and_protection_are_propagated(self) -> None:
        runtime = self._runtime(self.RISK_CODE)
        signal = _bar("rb", 15, BASE, "3500")
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        intent = runtime.intents[0]
        # 初始资金 1,000,000 × 1% ÷ (100 点 × 乘数 10) = 10 手。
        assert intent.quantity == Decimal("10")
        assert intent.quantity_mode == "RISK"
        assert intent.requested_lots is None
        assert intent.stop_loss_price == Decimal("3400")
        assert intent.take_profit_price == Decimal("3600")
        created = [event for event in runtime.events if event.event_type == "ACTION_INTENT_CREATED"]
        assert created[0].payload["stop_loss_price"] == "3400"
        assert created[0].payload["take_profit_price"] == "3600"

    def test_fixed_lots_are_not_overridden(self) -> None:
        code = (
            "from futures_trading.strategy_sdk import Strategy\n"
            "\n"
            "class S(Strategy):\n"
            "    def on_bar(self, ctx, bar):\n"
            '        ctx.open(bar.symbol, "LONG", lots=3, stop_loss=3400, take_profit=3600)\n'
        )
        runtime = self._runtime(code)
        signal = _bar("rb", 15, BASE, "3500")
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        intent = runtime.intents[0]
        assert intent.quantity == Decimal("3")
        assert intent.quantity_mode == "FIXED"
        assert intent.requested_lots == 3
        assert intent.stop_loss_price == Decimal("3400")
        assert intent.take_profit_price == Decimal("3600")

    def test_risk_without_stop_is_rejected_not_defaulted_to_one_lot(self) -> None:
        code = (
            "from futures_trading.strategy_sdk import Strategy\n"
            "\n"
            "class S(Strategy):\n"
            "    def on_bar(self, ctx, bar):\n"
            '        stop = ctx.params.get("stop")\n'
            '        ctx.open(bar.symbol, "LONG", stop_loss=stop)\n'
        )
        runtime = self._runtime(code)
        signal = _bar("rb", 15, BASE, "3500")
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        assert runtime.intents == ()
        rejected = [
            event
            for event in runtime.events
            if event.event_type == "INTENT_REJECTED" and event.payload.get("error_code") == "LOTS_RISK_UNSUPPORTED"
        ]
        assert rejected

    def test_default_template_still_creates_and_runs(self) -> None:
        """默认模板（SMA 金叉 + ATR 止损）在 SDK v2 下仍可创建/运行。"""
        from futures_trading.trading.application.strategy.default_strategies import (
            TREND_ATR_CODE,
        )

        # 前 60 根缓慢下跌给 ATR 预热，后 20 根拉升制造均线金叉。
        closes = [Decimal("3600") - Decimal("1") * index for index in range(60)]
        closes += [closes[-1] + Decimal("30") * (index + 1) for index in range(20)]
        bars = [
            _bar(
                "rb",
                15,
                BASE + timedelta(minutes=15 * index),
                str(close),
            )
            for index, close in enumerate(closes)
        ]
        spec = _spec(
            plan=_plan(source="custom_code"),
            kind="CODE",
            source_code=TREND_ATR_CODE,
            entrypoints={"s1": "DefaultTrendAtr"},
        )
        runtime = create_live_runtime(
            spec,
            bars={("rb", "15m"): bars, ("rb", "1m"): _exec_bars(count=2000)},
        )
        assert isinstance(runtime, CodeLiveRuntime)
        result = runtime.replay()
        opens = [intent for intent in result.intents if intent.action == "OPEN"]
        assert opens, "默认模板应产生开仓 intent"
        assert opens[0].stop_loss_price is not None
        assert opens[0].quantity > 0

    def test_invalid_protection_price_rejects_open(self) -> None:
        code = (
            "from futures_trading.strategy_sdk import Strategy\n"
            "\n"
            "class S(Strategy):\n"
            "    def on_bar(self, ctx, bar):\n"
            '        ctx.open(bar.symbol, "LONG", lots=1, stop_loss=3600)\n'
        )
        runtime = self._runtime(code)
        signal = _bar("rb", 15, BASE, "3500")
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        assert runtime.intents == ()
        rejected = [
            event
            for event in runtime.events
            if event.event_type == "INTENT_REJECTED" and event.payload.get("error_code") == "PROTECTION_INVALID"
        ]
        assert rejected


class TestCodeSandboxRuntime:
    @pytest.mark.asyncio
    async def test_start_payload_has_no_parent_exec_and_roundtrip(self, monkeypatch: pytest.MonkeyPatch) -> None:
        created: list[_FakeSandbox] = []

        def factory(**kwargs: Any) -> _FakeSandbox:
            sandbox = _FakeSandbox(**kwargs)
            sandbox.responses = [
                {
                    "type": "result",
                    "rule_id": "s1",
                    "symbol": "rb",
                    "actions": [
                        {
                            "action": "OPEN",
                            "symbol": "rb",
                            "direction": "LONG",
                            "reason": "b",
                            "lots": 1,
                        }
                    ],
                    "logs": [],
                    "state": {"phase": "ARMED"},
                    "phase": "ARMED",
                    "reason": "b",
                    "error": None,
                    "private_access": False,
                }
            ]
            created.append(sandbox)
            return sandbox

        monkeypatch.setattr(strategy_live_code_sandbox, "SandboxProcess", factory)
        runtime = _code_runtime()
        await runtime.start_code_sandbox()
        assert created and created[0].init is not None
        # C5 回归：CODE 启动必须显式使用 live_sandbox_worker，默认旧 strategy_worker
        # 会以 SDK v1 加载 SDK v2 源码 → 0 个 Strategy 子类。
        assert created[0].worker_module == "futures_trading.processes.live_sandbox_worker"
        assert created[0].data_dir is None
        init = created[0].init
        assert init["entrypoints"] == {"s1": "S"}
        assert "class S(Strategy)" in str(init["code"])
        assert runtime.sandbox_active is True

        signal = _bar("rb", 15, BASE, "3500")
        runtime.register_bar(signal)
        await runtime.evaluate_signal_bar(signal, "s1")
        assert len(runtime.intents) == 1 and runtime.intents[0].action == "OPEN"
        assert runtime._states[("rb", "s1")]["phase"] == "ARMED"
        assert any(event.event_type == "PHASE_CHANGED" for event in runtime.events)
        request = created[0].requests[0]
        assert request["type"] == "bar" and request["rule_id"] == "s1"
        assert request["context"]["recovering"] is False
        await runtime.stop_code_sandbox()
        assert created[0].stopped is True
        assert runtime.sandbox_active is False

    @pytest.mark.asyncio
    async def test_timeout_terminates_worker_and_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sandboxes: list[_FakeSandbox] = []

        def factory(**kwargs: Any) -> _FakeSandbox:
            sandbox = _FakeSandbox(**kwargs)
            sandbox.responses = [TimeoutError()]
            sandboxes.append(sandbox)
            return sandbox

        monkeypatch.setattr(strategy_live_code_sandbox, "SandboxProcess", factory)
        runtime = _code_runtime()
        await runtime.start_code_sandbox()
        signal = _bar("rb", 15, BASE, "3500")
        runtime.register_bar(signal)
        with pytest.raises(SandboxError, match="超时"):
            await runtime.evaluate_signal_bar(signal, "s1")
        assert sandboxes[0].stopped is True
        assert runtime.sandbox_active is False

    @pytest.mark.asyncio
    async def test_private_access_result_is_fatal(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def factory(**_kwargs: Any) -> _FakeSandbox:
            sandbox = _FakeSandbox()
            sandbox.responses = [
                {
                    "type": "result",
                    "actions": [],
                    "state": {},
                    "private_access": True,
                    "error": "SDK_PRIVATE_ACCESS: ctx._runtime",
                }
            ]
            return sandbox

        monkeypatch.setattr(strategy_live_code_sandbox, "SandboxProcess", factory)
        runtime = _code_runtime()
        await runtime.start_code_sandbox()
        signal = _bar("rb", 15, BASE, "3500")
        runtime.register_bar(signal)
        with pytest.raises(SdkPrivateAccessError, match="SDK_PRIVATE_ACCESS"):
            await runtime.evaluate_signal_bar(signal, "s1")

    @pytest.mark.asyncio
    async def test_user_error_only_affects_symbol_rule(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def factory(**_kwargs: Any) -> _FakeSandbox:
            sandbox = _FakeSandbox()
            sandbox.responses = [
                {
                    "type": "result",
                    "actions": [],
                    "state": {},
                    "error": "ZeroDivisionError: division by zero",
                    "private_access": False,
                }
            ]
            return sandbox

        monkeypatch.setattr(strategy_live_code_sandbox, "SandboxProcess", factory)
        runtime = _code_runtime()
        await runtime.start_code_sandbox()
        signal = _bar("rb", 15, BASE, "3500")
        runtime.register_bar(signal)
        await runtime.evaluate_signal_bar(signal, "s1")
        assert runtime.intents == ()
        assert runtime._states[("rb", "s1")]["error_state"] == "ERROR"
        assert any(
            event.event_type == "STATE_INVALID" and event.payload.get("error") == "RuntimeError"
            for event in runtime.events
        )

    @pytest.mark.skipif(shutil.which("bwrap") is None, reason="环境无 bwrap")
    @pytest.mark.asyncio
    async def test_code_sandbox_real_bwrap_loads_entrypoints(self) -> None:
        """C5 真实冒烟：CodeLiveRuntime 用 live worker 启动并执行 SDK v2 入口。

        旧实现落到 ``strategy_worker``（SDK v1）→ 0 个 Strategy 子类、ready 变 error；
        本测试不 mock SandboxProcess，真实走 bwrap + live_sandbox_worker。
        """
        runtime = _code_runtime()
        try:
            await runtime.start_code_sandbox()
        except SandboxUnavailable as exc:
            pytest.skip(f"环境不支持 bwrap 沙箱：{exc}")
        try:
            assert runtime.sandbox_active is True
            signal = _bar("rb", 15, BASE, "3500")
            runtime.register_bar(signal)
            await runtime.evaluate_signal_bar(signal, "s1")
            assert [item.action for item in runtime.intents] == ["OPEN"]
        finally:
            await runtime.stop_code_sandbox()

    @pytest.mark.skipif(shutil.which("bwrap") is None, reason="环境无 bwrap")
    @pytest.mark.asyncio
    async def test_code_sandbox_real_bwrap_1m_to_1m_next_bar(self) -> None:
        """C5 真实 CODE 1m→1m 冒烟：执行窗口紧邻 bar.ts+1m 且不被新信号取代。"""
        plan = _plan(source="custom_code", evaluation=["1m"])
        spec = _spec(
            plan=plan,
            kind="CODE",
            source_code=TestCodeReplay.CODE,
            entrypoints={"s1": "S"},
        )
        runtime = create_live_runtime(spec, bars={("rb", "1m"): _exec_bars(count=5)})
        assert isinstance(runtime, CodeLiveRuntime)
        try:
            await runtime.start_code_sandbox()
        except SandboxUnavailable as exc:
            pytest.skip(f"环境不支持 bwrap 沙箱：{exc}")
        try:
            first = _bar("rb", 1, BASE, "3500")
            runtime.register_bar(first)
            await runtime.evaluate_signal_bar(first, "s1")
            pending = runtime.pending_intents[0]
            assert pending.execution_open_ts == BASE + timedelta(minutes=1)

            second = _bar("rb", 1, BASE + timedelta(minutes=1), "3501")
            runtime.register_bar(second)
            handed = runtime.execution_window(second)
            assert [item.intent_key for item in handed] == [pending.intent_key]
            assert handed[0].status == "EXECUTING"

            # 同一根 1m bar 的新信号不得取代已进入执行窗口的旧 intent。
            await runtime.evaluate_signal_bar(second, "s1")
            assert len(runtime.intents) == 1
            assert runtime.intents[0].status == "EXECUTING"
            assert not any(event.event_type == "INTENT_SUPERSEDED" for event in runtime.events)
        finally:
            await runtime.stop_code_sandbox()
