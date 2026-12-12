"""strategy_core：真实 bwrap 下恶意 CODE 的报单总线零发布。"""

from __future__ import annotations

import shutil
from dataclasses import replace
from datetime import timedelta

import pytest

from futures_trading.platform.sandbox import SandboxError
from futures_trading.platform.sandbox_protocol import bar_to_payload
from futures_trading.strategy_sdk import SdkPrivateAccessError
from futures_trading.trading.application.strategy.live import strategy_live_code_sandbox as strategy_live_code_sandbox
from futures_trading.trading.application.strategy.live import strategy_live_flush as strategy_live_flush
from futures_trading.trading.application.strategy.live import strategy_live_runtime as strategy_live_runtime
from futures_trading.trading.application.strategy.live.strategy_live_runtime import (
    create_live_runtime,
)

from ._strategy_live_core_support import (
    _CODE_SOURCE,
    _R235_BASE,
    _FakeBus,
    _r235_bar,
    _r235_consume,
    _r235_live,
    _r235_spec,
    _r235_started,
)

pytestmark = pytest.mark.asyncio



@pytest.mark.skipif(shutil.which("bwrap") is None, reason="环境无 bwrap")
class TestRealBwrapZeroTradeOrderBus:
    """R-23.5 T3：真实 bwrap 下的恶意 CODE 不得产生 trade.order / intent。

    与 ``tests/application/test_strategy_live_runtime.py`` 的 5 个 bwrap 用例
    互补：这里不直接调 runtime，而是走生产 ``_consume_live_bars`` +
    ``StrategySupervisor`` + 总线替身，断言**交给 outbox 的报单**与落库
    intent 均为零，避免只查 ``runtime.intents`` 列表造成的假绿。
    """

    PRIVATE_ACCESS_CODE = """
from futures_trading.strategy_sdk import Strategy

class S(Strategy):
    def on_bar(self, ctx, bar):
        ctx._runtime
"""

    NEGATIVE_LOTS_CODE = """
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

    STEAL_OPEN_CODE = """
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

    TOUCH_OTHER_CLOSE_CODE = """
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

    async def test_private_access_never_reaches_bus(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # load_live_spec 在保存路径就会拒绝私有属性；这里模拟已入库旧代码
        # 被篡改后进入运行时（与 application 层用例同一手法）。
        spec = replace(
            _r235_spec("si-r235-private", _CODE_SOURCE, entrypoints={"s1": "S"}),
            code=self.PRIVATE_ACCESS_CODE,
        )
        runtime = create_live_runtime(spec, bars={})
        assert isinstance(runtime, strategy_live_runtime.CodeLiveRuntime)
        try:
            with pytest.raises(SandboxError, match="初始化失败"):
                await runtime.start_code_sandbox()
            assert runtime.sandbox_active is False
            persisted: list[dict[str, object]] = []
            bus = _FakeBus([bar_to_payload(_r235_bar(15, _R235_BASE, "3500"))])
            # 即使 supervisor 继续消费，父进程 replay 加载同一源码也会被静态
            # 门禁拒绝；落库 intent 与 outbox 报单均必须为零。
            with pytest.raises(SdkPrivateAccessError):
                await _r235_consume(monkeypatch, runtime, _r235_live(spec), bus, persisted)
            assert persisted == []
            assert runtime.intents == ()
        finally:
            await runtime.stop_code_sandbox()

    async def test_negative_lots_bypass_never_reaches_bus(self, monkeypatch: pytest.MonkeyPatch) -> None:
        spec = _r235_spec(
            "si-r235-lots",
            self.NEGATIVE_LOTS_CODE,
            entrypoints={"s1": "S"},
        )
        runtime = await _r235_started(spec)
        bus = _FakeBus(
            [
                bar_to_payload(_r235_bar(15, _R235_BASE, "3500")),
                bar_to_payload(_r235_bar(1, _R235_BASE + timedelta(minutes=16), "3502")),
            ]
        )
        persisted: list[dict[str, object]] = []
        try:
            await _r235_consume(monkeypatch, runtime, _r235_live(spec), bus, persisted)
            # 父进程复核 lots 后拒绝：无 intent 落库、无 outbox 报单。
            assert runtime.intents == ()
            assert persisted == []
            rejected = [event for event in runtime.events if event.event_type == "INTENT_REJECTED"]
            assert rejected
            assert rejected[-1].payload.get("error_code") == "LOTS_INVALID"
        finally:
            await runtime.stop_code_sandbox()

    async def test_direct_open_cannot_steal_ownership_on_bus(self, monkeypatch: pytest.MonkeyPatch) -> None:
        spec = _r235_spec(
            "si-r235-steal",
            self.STEAL_OPEN_CODE,
            entrypoints={"s1": "A", "s2": "B"},
            rule_ids=("s1", "s2"),
        )
        runtime = await _r235_started(spec)
        live = _r235_live(spec)
        first_bus = _FakeBus(
            [
                bar_to_payload(_r235_bar(15, _R235_BASE, "3500")),
                bar_to_payload(_r235_bar(1, _R235_BASE + timedelta(minutes=16), "3502")),
            ]
        )
        first_persisted: list[dict[str, object]] = []
        first_orders: list[dict[str, object]] = []
        try:
            await _r235_consume(
                monkeypatch,
                runtime,
                live,
                first_bus,
                first_persisted,
                first_orders,
            )
            # 规则 A 的合法开仓是唯一允许进入 outbox 的一单。
            assert len(first_orders) == 1
            assert first_orders[0]["offset"] == "OPEN"
            assert {item["rule_id"] for item in first_persisted} == {"s1"}

            second_bus = _FakeBus(
                [
                    bar_to_payload(_r235_bar(15, _R235_BASE + timedelta(minutes=15), "3510")),
                    bar_to_payload(_r235_bar(1, _R235_BASE + timedelta(minutes=31), "3512")),
                ]
            )
            second_persisted: list[dict[str, object]] = []
            second_orders: list[dict[str, object]] = []
            await _r235_consume(
                monkeypatch,
                runtime,
                live,
                second_bus,
                second_persisted,
                second_orders,
            )
            assert second_orders == []
            assert [item for item in second_persisted if item["rule_id"] == "s2"] == []
            blocked = [
                event
                for event in runtime.events
                if event.event_type == "POSITION_HELD_BLOCKED" and event.rule_id == "s2"
            ]
            assert blocked
            assert blocked[-1].payload.get("owner_rule") == "s1"
            assert runtime.ownership_view == {}
        finally:
            await runtime.stop_code_sandbox()

    async def test_direct_close_cannot_touch_other_rule_on_bus(self, monkeypatch: pytest.MonkeyPatch) -> None:
        spec = _r235_spec(
            "si-r235-close",
            self.TOUCH_OTHER_CLOSE_CODE,
            entrypoints={"s1": "A", "s2": "B"},
            rule_ids=("s1", "s2"),
        )
        runtime = await _r235_started(spec)
        live = _r235_live(spec)
        first_bus = _FakeBus(
            [
                bar_to_payload(_r235_bar(15, _R235_BASE, "3500")),
                bar_to_payload(_r235_bar(1, _R235_BASE + timedelta(minutes=16), "3502")),
            ]
        )
        first_persisted: list[dict[str, object]] = []
        first_orders: list[dict[str, object]] = []
        try:
            await _r235_consume(
                monkeypatch,
                runtime,
                live,
                first_bus,
                first_persisted,
                first_orders,
            )
            assert len(first_orders) == 1
            opens = [intent for intent in runtime.intents if intent.action == "OPEN" and intent.status == "EXECUTING"]
            assert len(opens) == 1
            runtime.apply_fill(opens[0].intent_key, ts=_R235_BASE + timedelta(minutes=16))
            assert runtime.ownership_view["rb"].rule_id == "s1"

            second_bus = _FakeBus(
                [
                    bar_to_payload(_r235_bar(15, _R235_BASE + timedelta(minutes=15), "3510")),
                    bar_to_payload(_r235_bar(1, _R235_BASE + timedelta(minutes=31), "3512")),
                ]
            )
            second_persisted: list[dict[str, object]] = []
            second_orders: list[dict[str, object]] = []
            await _r235_consume(
                monkeypatch,
                runtime,
                live,
                second_bus,
                second_persisted,
                second_orders,
            )
            # 规则 B 的 CLOSE 被 NO_POSITION 拒绝：A 的归属不动、零 outbox 报单。
            # 第二组 flush 只可能续写 A 已成交 intent 的状态（apply_fill 后
            # 尚未 drain），绝不能出现 B 的 intent。
            assert second_orders == []
            assert [item for item in second_persisted if item["rule_id"] == "s2"] == []
            assert runtime.ownership_view["rb"].rule_id == "s1"
            rejected = [
                event for event in runtime.events if event.event_type == "INTENT_REJECTED" and event.rule_id == "s2"
            ]
            assert rejected
            assert rejected[-1].payload.get("error_code") == "NO_POSITION"
        finally:
            await runtime.stop_code_sandbox()
