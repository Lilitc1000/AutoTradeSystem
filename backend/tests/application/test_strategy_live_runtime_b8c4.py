"""运行时：LIVE 阻断、DRAINING 与换月 ownership。"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from futures_trading.common.market_data_dto import Bar
from futures_trading.trading.application.roll import RollEvent
from futures_trading.trading.application.strategy.live import strategy_live_code_sandbox as strategy_live_code_sandbox
from futures_trading.trading.application.strategy.live import strategy_live_runtime as strategy_live_runtime
from futures_trading.trading.application.strategy.live.strategy_live_runtime import (
    IrLiveRuntime,
    create_live_runtime,
)
from tests.application._strategy_live_runtime_support import (
    _bar,
    _condition,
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


class TestB8C4LiveBlockAndDraining:
    """DRAINING/链路阻断只取消未执行 OPEN，CLOSE 与恢复语义保留。"""

    def _pending_open(self) -> Any:
        spec = _spec(ir=_ir())
        runtime = create_live_runtime(spec, bars={("rb", "1m"): _exec_bars(count=20)})
        signal = _bar("rb", 15, BASE, "3500")
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        intents = [item for item in runtime.intents if item.action == "OPEN"]
        assert len(intents) == 1
        assert intents[0].status in {"PENDING", "EXECUTING", "UNKNOWN"}
        return runtime, intents[0]

    def test_draining_cancels_pending_open_only(self) -> None:
        runtime, intent = self._pending_open()
        runtime.set_draining(True)
        current = {item.intent_key: item for item in runtime.intents}[intent.intent_key]
        assert current.status == "CANCELLED"
        assert current.cancel_reason == "DRAINING"
        assert any(event.event_type == "INTENT_CANCELLED" for event in runtime.events)
        # 重复设置不得重复取消/写事件。
        before = len([event for event in runtime.events if event.event_type == "INTENT_CANCELLED"])
        runtime.set_draining(True)
        after = len([event for event in runtime.events if event.event_type == "INTENT_CANCELLED"])
        assert before == after

    def test_live_block_cancels_open_and_recovers(self) -> None:
        runtime, intent = self._pending_open()
        assert runtime.set_live_blocked("QUOTE_UNAVAILABLE", detail="rb/rb2510: unavailable")
        assert runtime.live_block_reason == "QUOTE_UNAVAILABLE"
        current = {item.intent_key: item for item in runtime.intents}[intent.intent_key]
        assert current.status == "CANCELLED"
        assert current.cancel_reason == "QUOTE_UNAVAILABLE"
        assert any(event.event_type == "DATA_GAP" for event in runtime.events)
        # 幂等：同一原因重复设置不重复写事件。
        assert runtime.set_live_blocked("QUOTE_UNAVAILABLE") is False
        assert runtime.set_live_blocked(None)
        assert runtime.live_block_reason is None
        assert any(event.event_type == "DATA_GAP_RECOVERED" for event in runtime.events)

    def test_blocked_signal_does_not_create_open_intent(self) -> None:
        runtime = create_live_runtime(_spec(ir=_ir()), bars={("rb", "1m"): _exec_bars(count=20)})
        runtime.set_live_blocked("DATA_GAP", detail="交易会话不可用")
        signal = _bar("rb", 15, BASE + timedelta(minutes=15), "3500")
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        assert [item for item in runtime.intents if item.action == "OPEN"] == []
        rejected = [event for event in runtime.events if event.event_type == "INTENT_REJECTED"]
        assert rejected
        assert rejected[-1].payload.get("error_code") == "LIVE_FEED_UNAVAILABLE"

    def test_code_book_cancels_pending_open_only(self) -> None:
        created: list[Any] = []

        def emit(event_type: str, **kwargs: Any) -> None:
            created.append((event_type, kwargs))

        book = strategy_live_runtime.LiveIntentBook(
            instance_id="si-book",
            account_id=7,
            execution_timeframe="1m",
            execution_opens={"rb": [BASE, BASE + timedelta(minutes=1)]},
            emit=emit,
        )
        book.enable_live()
        book.create(
            rule_id="s1",
            symbol="rb",
            contract="rb2510",
            action="OPEN",
            direction="LONG",
            quantity=Decimal("1"),
            signal_bar_close_ts=BASE,
            signal_bar_close=Decimal("3500"),
            signal_timeframe="15m",
            reason="test",
        )
        cancelled = book.cancel_pending_opens("DRAINING", BASE + timedelta(minutes=1))
        assert len(cancelled) == 1
        assert cancelled[0].status == "CANCELLED"
        assert cancelled[0].cancel_reason == "DRAINING"
        assert book.cancel_pending_opens("DRAINING", BASE) == []


class TestB8C4QuoteBlockIsolation:
    """P0：行情不可用按 (symbol, contract) 隔离，不波及其它品种。"""

    def _two_symbol_runtime(self) -> Any:
        spec = _spec(
            plan=_plan(["rb", "cu"]),
            ir=_ir(symbols=["rb", "cu"], rules=[_rule(symbols=["rb", "cu"])]),
        )
        runtime = create_live_runtime(
            spec,
            bars={
                ("rb", "1m"): _exec_bars("rb", count=20),
                ("cu", "1m"): _exec_bars("cu", count=20),
            },
        )
        for symbol in ("rb", "cu"):
            signal = _bar(symbol, 15, BASE, "3500")
            runtime.register_bar(signal)
            runtime.on_signal_bar(signal, "s1")
        return runtime

    def test_quote_block_only_cancels_matching_contract(self) -> None:
        runtime = self._two_symbol_runtime()
        opens = {item.symbol: item for item in runtime.intents if item.action == "OPEN"}
        assert set(opens) == {"rb", "cu"}
        assert runtime.set_quote_blocked("rb", "rb2510", "QUOTE_UNAVAILABLE", detail="rb/rb2510: unavailable")
        current = {item.symbol: item for item in runtime.intents if item.action == "OPEN"}
        assert current["rb"].status == "CANCELLED"
        assert current["rb"].cancel_reason == "QUOTE_UNAVAILABLE"
        # cu 的未执行开仓不受影响。
        assert current["cu"].status == "PENDING"
        assert runtime.quote_blocked_reason("rb", "rb2510") == "QUOTE_UNAVAILABLE"
        assert runtime.quote_blocked_reason("cu", "cu2510") is None
        assert runtime.live_block_reason == "QUOTE_UNAVAILABLE"
        assert any(
            event.event_type == "DATA_GAP" and event.payload.get("scope") == "quote" and event.symbol == "rb"
            for event in runtime.events
        )
        # 恢复只清除该合约；重复/恢复幂等。
        assert runtime.set_quote_blocked("rb", "rb2510", None)
        assert runtime.set_quote_blocked("rb", "rb2510", None) is False
        assert runtime.quote_blocked_reason("rb", "rb2510") is None
        assert any(
            event.event_type == "DATA_GAP_RECOVERED" and event.payload.get("scope") == "quote"
            for event in runtime.events
        )

    def test_quote_block_does_not_cancel_other_contract_on_same_symbol(self) -> None:
        spec = _spec(ir=_ir())
        runtime = create_live_runtime(spec, bars={("rb", "1m"): _exec_bars("rb", count=20)})
        signal = _bar("rb", 15, BASE, "3500", contract="rb2510")
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        assert runtime.set_quote_blocked("rb", "rb2601", "QUOTE_UNAVAILABLE")
        open_intent = next(item for item in runtime.intents if item.action == "OPEN")
        # 阻断的是另一个合约（换月后的合约），当前 intent 不取消。
        assert open_intent.status == "PENDING"


class TestB8CRollOwnership:
    """R-23.4：换月后普通 CLOSE 不得串到新主力合约，ownership 正常释放。

    换月事件用 ``RollEvent`` 构造，行情通过 bar 注入；不连 CTP/Redis/DB。
    """

    def _roll_event(self) -> RollEvent:
        return RollEvent(
            symbol="rb",
            ts=BASE + timedelta(minutes=2),
            old_contract="rb2510",
            new_contract="rb2601",
            old_price=Decimal("3600"),
            new_price=Decimal("2900"),
            source="l7_l8",
            verified=True,
        )

    def _machine_rule(self) -> dict[str, Any]:
        machine = {
            "initial": "FLAT",
            "states": {
                "FLAT": {
                    "on": [
                        {
                            "to": "LONG",
                            "when": _condition(tf="1m", cmp="GT", value="3000"),
                            "actions": [{"type": "OPEN", "direction": "LONG", "lots": 1}],
                        }
                    ]
                },
                "LONG": {
                    "on": [
                        {
                            "to": "FLAT",
                            "when": _condition(tf="1m", cmp="LT", value="3000"),
                            "actions": [{"type": "CLOSE", "scope": "rule"}],
                        }
                    ]
                },
            },
        }
        return _rule(
            timeframes=["1m"],
            evaluate_on=["1m"],
            conditions=_condition(tf="1m"),
            actions=[],
            state_machine=machine,
        )

    def _drive(self, runtime: Any, bars: list[Bar], rule_ids: tuple[str, ...]) -> None:
        for item in bars:
            runtime.register_bar(item)
            for intent in runtime.execution_window(item):
                runtime.apply_execution_fill(
                    intent.intent_key,
                    quantity=Decimal("1"),
                    ts=item.ts + timedelta(minutes=item.interval_minutes),
                )
            for rule_id in rule_ids:
                runtime.on_signal_bar(item, rule_id)

    def test_roll_over_close_keeps_owned_contract(self) -> None:
        roll = self._roll_event()
        spec = _spec(
            plan=_plan(evaluation=["1m"]),
            ir=_ir(evaluation=["1m"], rules=[self._machine_rule()]),
        )
        bars = [
            _bar("rb", 1, BASE, "3600", contract=roll.old_contract),
            _bar("rb", 1, BASE + timedelta(minutes=1), "3600", contract=roll.old_contract),
            _bar("rb", 1, BASE + timedelta(minutes=2), "2900", contract=roll.new_contract),
            _bar("rb", 1, BASE + timedelta(minutes=3), "2900", contract=roll.new_contract),
        ]
        runtime = create_live_runtime(spec, bars={("rb", "1m"): bars})
        assert isinstance(runtime, IrLiveRuntime)
        self._drive(runtime, bars, ("s1",))

        closes = [item for item in runtime.intents if item.action == "CLOSE"]
        assert len(closes) == 1
        # 换月信号 bar 是新合约，但平仓必须回到 ownership 所在旧合约。
        assert closes[0].contract == roll.old_contract
        assert {item.contract for item in runtime.intents} == {roll.old_contract}
        released = [event for event in runtime.events if event.event_type == "OWNERSHIP_RELEASED"]
        assert released and released[-1].payload["contract"] == roll.old_contract
        assert runtime.ownership_view == {}
