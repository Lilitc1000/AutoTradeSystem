"""运行时：真实 bwrap 安全注入与换月序列。"""

from __future__ import annotations

import shutil
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from futures_trading.common.market_data_dto import Bar
from futures_trading.common.trading_calendar import trading_day_of
from futures_trading.platform.sandbox import SandboxError, SandboxUnavailable
from futures_trading.trading.application.roll import RollBook, RollEvent
from futures_trading.trading.application.strategy.live import strategy_live_code_sandbox as strategy_live_code_sandbox
from futures_trading.trading.application.strategy.live import strategy_live_runtime as strategy_live_runtime
from futures_trading.trading.application.strategy.live.strategy_ir_types import _IndicatorSeries
from futures_trading.trading.application.strategy.live.strategy_live_runtime import (
    CodeLiveRuntime,
    LiveRollAdjuster,
    create_live_runtime,
)
from futures_trading.trading.domain.strategy_ir.indicators import compute_indicator
from tests.application._strategy_live_runtime_support import (
    CODE_REPLAY_SOURCE,
    _bar,
    _exec_bars,
    _ir,
    _plan,
    _rule,
    _spec,
)
from tests.application._strategy_live_runtime_support import (
    _inject_ir_cost_model as _inject_ir_cost_model,
)

# C5：live 运行时内部统一 naive 北京本地时间（容器 TZ=Asia/Shanghai）；测试
# 按同一口径构造，避免 aware 时间掩盖生产链路的口径不一致。
BASE = datetime(2026, 1, 5, 9, 0)


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="环境无 bwrap")
class TestRealBwrapSecurityInjection:
    """R-23.5：真实 bwrap 注入（绕过 SDK 方法）必须被父进程拒绝且不产生订单。

    CODE 静态门禁只拦私有属性/动态调用；公开的 ``ctx.actions`` 是可变列表，
    用户可绕过 ``ctx.open`` 的校验直接塞 ``IntentAction``。真实沙箱只回传
    声明动作，所有 ownership/手数/风控仍由父进程复核——本类用真实 bwrap
    （不 mock ``SandboxProcess``）证明越权动作会被拒绝、不生成 intent/订单。
    """

    # 绕过 ctx.open 的 lots 校验，直接构造负数手数的 IntentAction。
    INJECT_LOTS_CODE = """
from futures_trading.strategy_sdk import IntentAction, Strategy

class S(Strategy):
    def on_bar(self, ctx, bar):
        ctx.actions.append(
            IntentAction(
                action="OPEN",
                symbol=bar.symbol,
                direction="LONG",
                reason="bypass",
                lots=-5,
            )
        )
"""

    # 规则 B 直接注入 OPEN，绕过 ctx.open 尝试抢占规则 A 同品种归属。
    INJECT_OPEN_CODE = """
from futures_trading.strategy_sdk import IntentAction, Strategy

class A(Strategy):
    def on_bar(self, ctx, bar):
        ctx.open(bar.symbol, "LONG", lots=1, reason="normal")

class B(Strategy):
    def on_bar(self, ctx, bar):
        ctx.actions.append(
            IntentAction(
                action="OPEN",
                symbol=bar.symbol,
                direction="LONG",
                reason="bypass",
                lots=1,
            )
        )
"""

    # 规则 B 直接发 CLOSE，尝试平掉规则 A 的归属。
    INJECT_CLOSE_CODE = """
from futures_trading.strategy_sdk import IntentAction, Strategy

class A(Strategy):
    def on_bar(self, ctx, bar):
        if ctx.position(bar.symbol) is None:
            ctx.open(bar.symbol, "LONG", lots=1, reason="normal")

class B(Strategy):
    def on_bar(self, ctx, bar):
        ctx.actions.append(
            IntentAction(action="CLOSE", symbol=bar.symbol, reason="bypass")
        )
"""

    # 直接写运行态字段（data_gap/machine_state/error_state）尝试伪装状态。
    INJECT_STATE_CODE = """
from futures_trading.strategy_sdk import Strategy

class S(Strategy):
    def on_bar(self, ctx, bar):
        ctx.save_state(
            {
                "data_gap": True,
                "machine_state": "LONG",
                "error_state": "ERROR",
                "custom": "ok",
            }
        )
"""

    async def _started(
        self,
        code: str,
        *,
        plan: dict[str, Any] | None = None,
        entrypoints: dict[str, str] | None = None,
    ) -> CodeLiveRuntime:
        plan = plan or _plan(source="custom_code")
        spec = _spec(
            plan=plan,
            kind="CODE",
            source_code=code,
            entrypoints=entrypoints or {"s1": "S"},
        )
        runtime = create_live_runtime(spec, bars={("rb", "1m"): _exec_bars(count=40)})
        assert isinstance(runtime, CodeLiveRuntime)
        try:
            await runtime.start_code_sandbox()
        except SandboxUnavailable as exc:
            pytest.skip(f"环境不支持 bwrap 沙箱：{exc}")
        return runtime

    # 已保存/被篡改的旧代码可能绕过保存门禁进入运行时；worker 启动时仍会
    # 执行同一静态校验，私有属性代码必须 fail-closed，不能创建实例。
    PRIVATE_ACCESS_CODE = """
from futures_trading.strategy_sdk import Strategy

class S(Strategy):
    def on_bar(self, ctx, bar):
        ctx._runtime
"""

    @pytest.mark.asyncio
    async def test_real_bwrap_private_access_code_never_starts(self) -> None:
        from dataclasses import replace

        spec = _spec(
            plan=_plan(source="custom_code"),
            kind="CODE",
            source_code=CODE_REPLAY_SOURCE,
            entrypoints={"s1": "S"},
        )
        runtime = create_live_runtime(
            replace(spec, code=self.PRIVATE_ACCESS_CODE),
            bars={("rb", "1m"): _exec_bars(count=20)},
        )
        assert isinstance(runtime, CodeLiveRuntime)
        try:
            with pytest.raises(SandboxError, match="初始化失败"):
                await runtime.start_code_sandbox()
        finally:
            await runtime.stop_code_sandbox()
        # 沙箱未激活、没有 intent（因此没有订单可发布）。
        assert runtime.sandbox_active is False
        assert runtime.intents == ()

    @pytest.mark.asyncio
    async def test_real_bwrap_action_injection_cannot_bypass_lots(self) -> None:
        runtime = await self._started(self.INJECT_LOTS_CODE)
        try:
            signal = _bar("rb", 15, BASE, "3500")
            runtime.register_bar(signal)
            await runtime.evaluate_signal_bar(signal, "s1")
            # 父进程复核 lots：拒绝且不创建任何 intent（因此无订单可发布）。
            assert runtime.intents == ()
            assert runtime.pending_intents == ()
            rejected = [event for event in runtime.events if event.event_type == "INTENT_REJECTED"]
            assert rejected
            assert rejected[-1].payload.get("error_code") == "LOTS_INVALID"
        finally:
            await runtime.stop_code_sandbox()

    @pytest.mark.asyncio
    async def test_real_bwrap_direct_open_cannot_steal_ownership(self) -> None:
        runtime = await self._started(
            self.INJECT_OPEN_CODE,
            plan=_plan(rule_ids=["s1", "s2"], source="custom_code"),
            entrypoints={"s1": "A", "s2": "B"},
        )
        try:
            signal = _bar("rb", 15, BASE, "3500")
            runtime.register_bar(signal)
            await runtime.evaluate_signal_bar(signal, "s1")
            await runtime.evaluate_signal_bar(signal, "s2")
            pending = runtime.pending_intents
            assert [intent.rule_id for intent in pending] == ["s1"]
            blocked = [
                event
                for event in runtime.events
                if event.event_type == "POSITION_HELD_BLOCKED" and event.rule_id == "s2"
            ]
            assert blocked
            assert blocked[-1].payload.get("owner_rule") == "s1"
        finally:
            await runtime.stop_code_sandbox()

    @pytest.mark.asyncio
    async def test_real_bwrap_direct_close_cannot_touch_other_rule(self) -> None:
        runtime = await self._started(
            self.INJECT_CLOSE_CODE,
            plan=_plan(rule_ids=["s1", "s2"], source="custom_code"),
            entrypoints={"s1": "A", "s2": "B"},
        )
        try:
            execution = _exec_bars(count=40)
            first = _bar("rb", 15, BASE, "3500")
            second = _bar("rb", 15, BASE + timedelta(minutes=15), "3510")
            runtime.register_bar(first)
            await runtime.evaluate_signal_bar(first, "s1")
            open_intent = runtime.pending_intents[0]
            runtime.apply_fill(open_intent.intent_key, ts=execution[16].ts)
            assert runtime.ownership_view["rb"].rule_id == "s1"
            # 规则 B 注入 CLOSE：父进程按本规则 ownership 拒绝，A 的仓位不动。
            runtime.register_bar(second)
            await runtime.evaluate_signal_bar(second, "s2")
            assert runtime.ownership_view["rb"].rule_id == "s1"
            assert runtime.pending_intents == ()
            rejected = [
                event for event in runtime.events if event.event_type == "INTENT_REJECTED" and event.rule_id == "s2"
            ]
            assert rejected
            assert rejected[-1].payload.get("error_code") == "NO_POSITION"
        finally:
            await runtime.stop_code_sandbox()

    @pytest.mark.asyncio
    async def test_real_bwrap_state_injection_cannot_flip_runtime_guard(self) -> None:
        runtime = await self._started(self.INJECT_STATE_CODE)
        try:
            signal = _bar("rb", 15, BASE, "3500")
            runtime.register_bar(signal)
            await runtime.evaluate_signal_bar(signal, "s1")
            state = runtime._states[("rb", "s1")]
            # data_gap/machine_state/error_state 由父进程/ runtime 独占，
            # worker 回传值不得覆盖；用户自定义字段仍可保存。
            assert not bool(state.get("data_gap", False))
            assert state.get("machine_state") is None
            assert state.get("error_state") is None
            assert state.get("custom") == "ok"
            assert runtime.intents == ()
        finally:
            await runtime.stop_code_sandbox()


class TestLiveRollSeriesShift:
    """路 A Q3③：实盘指标窗口后复权——seed 精确复权 + 换月日首根增量平移。

    与 strategy_core 的装配一致：seed 段只吸收 td <= seed 最新交易日的事件
    （此处 seed 最新 td = 01-06 < 事件 td 01-07 → 全部延迟），事件在换月
    交易日首根 bar 注册前对整个窗口平移；平移后的窗口 == RollBook.adjust_bars
    对全量原始序列的结果（INV-ADJ-3，与内置 engine / CODE 回测同源）。
    """

    GAP = Decimal("48")

    CODE = (
        "from futures_trading.strategy_sdk import Strategy\n"
        "class S(Strategy):\n"
        "    def on_bar(self, ctx, bar):\n"
        "        pass\n"
    )

    def _raw_bars(self) -> list[Bar]:
        prices = [
            (datetime(2026, 1, 5, 9, 0), "3100"),
            (datetime(2026, 1, 5, 9, 1), "3101"),
            (datetime(2026, 1, 5, 21, 0), "3110"),
            (datetime(2026, 1, 5, 21, 1), "3111"),
            (datetime(2026, 1, 6, 9, 0), "3120"),
            (datetime(2026, 1, 6, 9, 1), "3121"),
            (datetime(2026, 1, 6, 21, 0), "3168"),
            (datetime(2026, 1, 6, 21, 1), "3169"),
        ]
        return [_bar("rb", 1, ts, price) for ts, price in prices]

    def _event(self) -> RollEvent:
        return RollEvent(
            symbol="rb",
            ts=datetime(2026, 1, 7, 9, 0),
            old_contract="rb2510",
            new_contract="rb2605",
            old_price=Decimal("3120"),
            new_price=Decimal("3168"),
            verified=True,
        )

    def _adjuster(self) -> Any:
        # difference 平移路径保留显式覆盖；ratio 默认另有专项用例。
        adjuster = LiveRollAdjuster("rb", [self._event()], mode="difference")
        adjuster.mark_seeded(trading_day_of(datetime(2026, 1, 6, 9, 1)))
        return adjuster

    def test_ir_shift_equals_adjust_bars(self) -> None:
        raw = self._raw_bars()
        seed, live_bars = raw[:6], raw[6:]
        condition = {
            "op": "CMP",
            "left": {
                "kind": "INDICATOR",
                "name": "atr",
                "params": {"period": 2},
                "tf": "1m",
            },
            "cmp": "GT",
            "right": {"kind": "CONST", "value": "0"},
        }
        spec = _spec(
            plan=_plan(evaluation=["1m"]),
            ir=_ir(
                evaluation=["1m"],
                rules=[_rule(timeframes=["1m"], evaluate_on=["1m"], conditions=condition)],
            ),
        )
        runtime = create_live_runtime(spec, bars={("rb", "1m"): seed})
        runtime.seed_history({("rb", "1m"): seed})

        pending = self._adjuster().on_bar_trading_day(trading_day_of(live_bars[0].ts))
        assert pending == [(self._event(), {"offset": self.GAP})]
        shifted = runtime.shift_symbol_history("rb", **pending[0][1])
        assert shifted == len(seed)
        for bar in live_bars:
            assert runtime.register_bar(bar)

        expected = RollBook({"rb": [self._event()]}).adjust_bars(raw, mode="difference")
        stored = runtime._closed[("rb", "1m")]
        assert len(stored) == len(expected)
        for got, want in zip(stored, expected, strict=False):
            assert got.ts == want.ts
            assert got.open == want.open
            assert got.high == want.high
            assert got.low == want.low
            assert got.close == want.close
            assert got.adj == want.adj
        # 指标序列重建：series 值 == 对 adj 期望序列的全新重放（换月点连续）
        assert len(runtime._series) == 1
        for series in runtime._series.values():
            assert series.name == "atr"
            fresh = _IndicatorSeries(series.name, series.params, series.interval_minutes)
            window: list[Bar] = []
            for bar in expected:
                window.append(bar)
                fresh.append(window)
            assert series.values == fresh.values

    def test_code_shift_rebuilds_indicator_state(self) -> None:
        raw = self._raw_bars()
        seed, live_bars = raw[:6], raw[6:]
        spec = _spec(
            plan=_plan(source="custom_code"),
            kind="CODE",
            source_code=self.CODE,
            entrypoints={"s1": "S"},
        )
        runtime = create_live_runtime(spec, bars={("rb", "1m"): seed})
        runtime.seed_history({("rb", "1m"): seed})
        params_key = (("period", "2"),)
        key = ("rb", "1m", "atr", params_key)
        runtime._indicator_states[key] = {}

        pending = self._adjuster().on_bar_trading_day(trading_day_of(live_bars[0].ts))
        runtime.shift_symbol_history("rb", **pending[0][1])

        # 增量状态重放 == 对 adj 期望序列（seed 段）的全新演进；prev 语义连续
        expected = RollBook({"rb": [self._event()]}).adjust_bars(raw, mode="difference")
        state = runtime._indicator_states[key]
        fresh_state: dict[str, object] = {}
        window: list[Bar] = []
        values: list[Decimal] = []
        for bar in expected[: len(seed)]:
            window.append(bar)
            value = compute_indicator("atr", {"period": 2}, window, fresh_state)
            if value is not None:
                values.append(value)
        assert state == fresh_state
        assert runtime._indicator_prev[key] == values[-2]
        assert runtime._indicator_cache.get(key) is None

        for bar in live_bars:
            assert runtime.register_bar(bar)
        stored = runtime._closed[("rb", 1)]
        assert [(bar.ts, bar.close, bar.adj) for bar in stored] == [(bar.ts, bar.close, bar.adj) for bar in expected]

    def test_adjuster_seed_absorbs_past_events(self) -> None:
        """mark_seeded 之后的过事件不再触发；未来事件延迟到其交易日首根。"""
        second = RollEvent(
            symbol="rb",
            ts=datetime(2026, 3, 5, 9, 0),
            old_contract="rb2605",
            new_contract="rb2610",
            old_price=Decimal("3200"),
            new_price=Decimal("3220"),
        )
        adjuster = LiveRollAdjuster("rb", [self._event(), second], mode="difference")
        adjuster.mark_seeded(trading_day_of(datetime(2026, 1, 8, 9, 0)))
        assert adjuster.on_bar_trading_day(trading_day_of(datetime(2026, 1, 9, 9, 0))) == []
        assert adjuster.on_bar_trading_day(trading_day_of(datetime(2026, 3, 5, 21, 0))) == [
            (second, {"offset": Decimal("20")})
        ]
        assert adjuster.on_bar_trading_day(trading_day_of(datetime(2026, 3, 6, 9, 0))) == []

    def test_adjuster_ratio_mode_factor(self) -> None:
        adjuster = LiveRollAdjuster("rb", [self._event()], mode="ratio")
        adjuster.mark_seeded(None)
        pending = adjuster.on_bar_trading_day(trading_day_of(datetime(2026, 1, 6, 21, 0)))
        assert pending == [(self._event(), {"factor": Decimal("3168") / Decimal("3120")})]

    def test_ir_shift_ratio_default_matches_adjust_bars(self) -> None:
        """ratio 默认（2026-11-27）：seed 段按 ratio 精确复权 + 换月首根
        factor 增量平移，与 adjust_bars 全量重算逐位一致（含 adj_factor）。"""
        raw = self._raw_bars()
        seed, live_bars = raw[:6], raw[6:]
        spec = _spec(
            plan=_plan(evaluation=["1m"]),
            ir=_ir(evaluation=["1m"], rules=[_rule(timeframes=["1m"], evaluate_on=["1m"])]),
        )
        runtime = create_live_runtime(spec, bars={("rb", "1m"): seed})
        runtime.seed_history({("rb", "1m"): seed})

        adjuster = LiveRollAdjuster("rb", [self._event()])  # 默认 ratio
        pending = adjuster.on_bar_trading_day(trading_day_of(live_bars[0].ts))
        factor = self._event().new_price / self._event().old_price
        assert pending == [(self._event(), {"factor": factor})]
        shifted = runtime.shift_symbol_history("rb", **pending[0][1])
        assert shifted == len(seed)
        for bar in live_bars:
            assert runtime.register_bar(bar)

        expected = RollBook({"rb": [self._event()]}).adjust_bars(raw)  # 默认 ratio
        stored = runtime._closed[("rb", "1m")]
        assert len(stored) == len(expected)
        for got, want in zip(stored, expected, strict=False):
            assert (got.ts, got.open, got.high, got.low, got.close, got.adj) == (
                want.ts,
                want.open,
                want.high,
                want.low,
                want.close,
                want.adj,
            )
            # 同段因子恒定：seed 旧段 factor=new/old，新段（真实价）恒 1
            assert got.adj_factor == want.adj_factor
        assert Decimal(stored[0].adj_factor) == factor
        assert stored[-1].adj_factor == Decimal("1")

    def test_uppercase_event_key_resolves_for_lowercase_symbol(self) -> None:
        """B-2：实盘平移路径的大写事件 key 判别力。

        事件文件 CZCE key 为大写（``TA``），实例 symbol 是小写（``ta``）：
        ``RollBook._key_for`` 大小写兜底必须命中，且换月交易日首根 bar
        触发 ``LiveRollAdjuster`` 平移（与 rb 用例同形状，仅大小写不同）。
        """
        event = RollEvent(
            symbol="TA",
            ts=datetime(2026, 1, 7, 9, 0),
            old_contract="TA501",
            new_contract="TA505",
            old_price=Decimal("5000"),
            new_price=Decimal("5048"),
            verified=True,
        )
        book = RollBook({"TA": [event]})
        events = book.events("ta")  # 实例 symbol 小写，事件文件 key 大写
        assert len(events) == 1
        assert events[0].symbol == "TA"
        adjuster = LiveRollAdjuster("ta", events, mode="difference")
        adjuster.mark_seeded(trading_day_of(datetime(2026, 1, 6, 9, 1)))
        pending = adjuster.on_bar_trading_day(trading_day_of(datetime(2026, 1, 7, 9, 0)))
        assert pending == [(event, {"offset": self.GAP})]
