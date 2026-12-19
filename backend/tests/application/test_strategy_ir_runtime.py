"""Strategy IR v1 回测运行时：事件/闭合 bar/三值/归属/执行窗口/lookahead。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from futures_trading.common.market_data_dto import Bar
from futures_trading.trading.application.strategy.live.strategy_ir_runtime import IrRuntime
from futures_trading.trading.application.strategy.live.strategy_ir_types import (
    FALSE,
    TRUE,
    UNKNOWN,
    IrIntent,
    LookaheadViolation,
)
from futures_trading.trading.domain.strategy_contract import StrategyContractViolation
from futures_trading.trading.domain.strategy_ir.validator import validate_ir
from tests.support.cost import legacy_cost_model

BASE = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)


def _bar(
    symbol: str,
    minutes: int,
    ts: datetime,
    price: str,
    *,
    volume: str = "100",
    final: bool | None = True,
    contract: str | None = None,
) -> Bar:
    value = Decimal(price)
    return Bar(
        symbol=symbol,
        interval_minutes=minutes,
        ts=ts,
        open=value,
        high=value + Decimal("5"),
        low=value - Decimal("5"),
        close=value,
        volume=Decimal(volume),
        contract=contract or f"{symbol}2510",
        final=final,
    )


def _plan(
    symbols: list[str] | None = None,
    *,
    execution: str = "1m",
    evaluation: list[str] | None = None,
    rule_ids: list[str] | None = None,
) -> dict[str, Any]:
    symbols = symbols or ["rb"]
    evaluation = evaluation or ["15m"]
    rule_ids = rule_ids or ["s1"]
    return {
        "schema_version": 1,
        "source": "form_generated",
        "universe": {"mode": "symbols", "symbols": symbols},
        "timeframes": {"execution": execution, "evaluation": evaluation},
        "rules": [
            {
                "id": rule_id,
                "name": rule_id,
                "summary": f"规则 {rule_id}",
                "execution": {"timeframe": execution, "mode": "next_open"},
            }
            for rule_id in rule_ids
        ],
    }


def _condition(
    *,
    tf: str = "15m",
    field: str = "close",
    cmp: str = "GT",
    value: str = "0",
) -> dict[str, Any]:
    return {
        "op": "CMP",
        "left": {"kind": "BAR_FIELD", "field": field, "tf": tf},
        "cmp": cmp,
        "right": {"kind": "CONST", "value": value},
    }


def _rule(
    rule_id: str = "s1",
    *,
    timeframes: list[str] | None = None,
    evaluate_on: list[str] | None = None,
    conditions: dict[str, Any] | None = None,
    actions: list[dict[str, Any]] | None = None,
    state_machine: dict[str, Any] | None = None,
    cooldown: dict[str, Any] | None = None,
    symbols: list[str] | None = None,
) -> dict[str, Any]:
    timeframes = timeframes or ["15m"]
    rule: dict[str, Any] = {
        "id": rule_id,
        "enabled": True,
        "symbols": symbols,
        "timeframes": timeframes,
        "evaluate_on": evaluate_on or timeframes,
        "conditions": conditions or _condition(tf=timeframes[0]),
        "actions": actions if actions is not None else [{"type": "OPEN", "direction": "LONG", "lots": 1}],
        "execution": {"mode": "next_open"},
        "cooldown": cooldown or {"after_open_bars": 0, "after_close_bars": 0, "scope": "entry"},
        "params": {},
    }
    if state_machine is not None:
        rule["state_machine"] = state_machine
    return rule


def _ir(
    *,
    symbols: list[str] | None = None,
    execution: str = "1m",
    evaluation: list[str] | None = None,
    rules: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    symbols = symbols or ["rb"]
    evaluation = evaluation or ["15m"]
    return {
        "schema_version": 1,
        "universe": {"mode": "symbols", "symbols": symbols},
        "timeframes": {"execution": execution, "evaluation": evaluation},
        "rules": rules or [_rule()],
        "position_policy": {
            "ownership": "open_rule",
            "reverse": False,
            "stack": False,
            "adopt_external": False,
            "max_open_per_symbol": 1,
        },
    }


def _runtime(
    *,
    plan: dict[str, Any] | None = None,
    ir: dict[str, Any] | None = None,
    bars: dict[tuple[str, str], list[Bar]] | None = None,
) -> IrRuntime:
    plan = plan or _plan()
    ir = ir or _ir()
    normalized = validate_ir(ir, plan=plan).normalized_ir
    from futures_trading.common.instrument_registry import get_instrument

    symbols = [str(symbol) for symbol in normalized["universe"]["symbols"]]
    return IrRuntime(
        instance_id="bt-ir-test",
        ir=normalized,
        plan=plan,
        bars=bars or {},
        instruments={symbol: get_instrument(symbol) for symbol in symbols},
        initial_capital=Decimal("1000000"),
        risk_per_trade_pct=Decimal("0.01"),
        cost_model=legacy_cost_model(symbols=("rb", "i")),
    )


def _exec_bars(symbol: str = "rb", minutes: int = 1, count: int = 30) -> list[Bar]:
    return [
        _bar(symbol, minutes, BASE + timedelta(minutes=minutes * index), str(3500 + index)) for index in range(count)
    ]


def _drive_signal(
    runtime: IrRuntime,
    signal_bar: Bar,
    execution_bars: list[Bar],
    rule_id: str = "s1",
) -> None:
    """注册信号 bar、评估、再按执行 bar 顺序推进（单测驱动 helper）。"""
    runtime.register_bar(signal_bar)
    runtime.on_signal_bar(signal_bar, rule_id)
    for bar in execution_bars:
        runtime.advance_to(bar.ts + timedelta(minutes=bar.interval_minutes))
        runtime.register_bar(bar)
        runtime.on_execution_bar(bar)


class TestExecutionSemantics:
    def test_signal_fills_next_execution_open_not_signal_bar(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = _exec_bars(count=20)
        runtime = _runtime(bars={("rb", "15m"): [signal], ("rb", "1m"): execution})
        _drive_signal(runtime, signal, execution)
        trades = runtime.trades
        assert len(trades) == 1
        trade = trades[0]
        # 15m 09:15 收盘信号；next_open 严格取 ts>09:15 的 1m bar（09:16 起点）。
        assert trade["ts"] == BASE + timedelta(minutes=16)
        assert trade["price"] == Decimal("3517")
        executed = [event for event in runtime.events if event.event_type == "INTENT_EXECUTED"]
        assert executed[0].ts == BASE + timedelta(minutes=17)
        assert executed[0].bar_close_ts == BASE + timedelta(minutes=17)
        assert executed[0].payload["execution_price_source"] == "bar_open"

    def test_15m_signal_to_3m_execution(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = [_bar("rb", 3, BASE + timedelta(minutes=3 * index), str(3500 + index)) for index in range(10)]
        runtime = _runtime(
            plan=_plan(execution="3m"),
            ir=_ir(execution="3m"),
            bars={("rb", "15m"): [signal], ("rb", "3m"): execution},
        )
        _drive_signal(runtime, signal, execution)
        assert runtime.trades[0]["ts"] == BASE + timedelta(minutes=18)
        executed = [event for event in runtime.events if event.event_type == "INTENT_EXECUTED"]
        # 09:15 起点 3m bar 已开盘，不能用；下一根实际执行 bar 是 09:18，收盘 09:21。
        assert executed[0].ts == BASE + timedelta(minutes=21)

    def test_missing_execution_bar_cancels_immediately(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = [_bar("rb", 3, BASE + timedelta(minutes=3 * index), str(3500 + index)) for index in (0, 1, 2, 3, 4)]
        runtime = _runtime(
            plan=_plan(execution="3m"),
            ir=_ir(execution="3m"),
            bars={("rb", "15m"): [signal], ("rb", "3m"): execution},
        )
        _drive_signal(runtime, signal, execution)
        assert runtime.trades == []
        cancelled = [event for event in runtime.events if event.event_type == "INTENT_CANCELLED"]
        assert cancelled
        assert cancelled[0].payload["cancel_reason"] == "EXECUTION_BAR_MISSING"
        assert runtime.cancelled_reasons == {"EXECUTION_BAR_MISSING": 1}

    def test_untradable_execution_bar_cancels(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = _exec_bars(count=20)
        execution[16] = _bar("rb", 1, BASE + timedelta(minutes=16), "3500", volume="0")
        runtime = _runtime(bars={("rb", "15m"): [signal], ("rb", "1m"): execution})
        _drive_signal(runtime, signal, execution)
        assert runtime.trades == []
        cancelled = [event for event in runtime.events if event.event_type == "INTENT_CANCELLED"]
        assert cancelled[0].payload["cancel_reason"] == "MARKET_NOT_TRADABLE"

    def test_second_bar_does_not_revive_cancelled_intent(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = [_bar("rb", 1, BASE + timedelta(minutes=index), str(3500 + index)) for index in range(16)]
        runtime = _runtime(bars={("rb", "15m"): [signal], ("rb", "1m"): execution})
        _drive_signal(runtime, signal, execution)
        assert runtime.trades == []
        assert runtime.cancelled_reasons.get("EXECUTION_BAR_MISSING") == 1


class TestConditionLogic:
    def _eval(self, runtime: IrRuntime, node: dict[str, Any], event_ts: datetime) -> str:
        return runtime.evaluate_condition(node, "rb", event_ts).value

    def test_three_valued_and_or_not(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        runtime = _runtime(
            ir=_ir(
                rules=[
                    _rule(
                        conditions={
                            "op": "CMP",
                            "left": {
                                "kind": "INDICATOR",
                                "name": "sma",
                                "params": {"period": 5},
                                "tf": "15m",
                            },
                            "cmp": "GT",
                            "right": {"kind": "CONST", "value": "0"},
                        }
                    )
                ]
            ),
            bars={("rb", "15m"): [signal]},
        )
        runtime.register_bar(signal)
        event_ts = BASE + timedelta(minutes=15)
        true_node = _condition(tf="15m")
        false_node = _condition(tf="15m", value="99999")
        unknown_node = {
            "op": "CMP",
            "left": {
                "kind": "INDICATOR",
                "name": "sma",
                "params": {"period": 5},
                "tf": "15m",
            },
            "cmp": "GT",
            "right": {"kind": "CONST", "value": "0"},
        }
        assert self._eval(runtime, {"op": "AND", "args": [true_node, false_node]}, event_ts) == FALSE
        assert self._eval(runtime, {"op": "AND", "args": [false_node, unknown_node]}, event_ts) == FALSE
        assert self._eval(runtime, {"op": "AND", "args": [true_node, unknown_node]}, event_ts) == UNKNOWN
        assert self._eval(runtime, {"op": "OR", "args": [false_node, unknown_node]}, event_ts) == UNKNOWN
        assert self._eval(runtime, {"op": "OR", "args": [true_node, unknown_node]}, event_ts) == TRUE
        assert self._eval(runtime, {"op": "NOT", "arg": unknown_node}, event_ts) == UNKNOWN
        assert self._eval(runtime, {"op": "NOT", "arg": true_node}, event_ts) == FALSE

    def test_and_chain_uses_multiple_timeframes_asof(self) -> None:
        bars: dict[tuple[str, str], list[Bar]] = {
            ("rb", "3m"): [
                _bar("rb", 3, BASE + timedelta(minutes=3 * index), str(3500 + index)) for index in range(30)
            ],
            ("rb", "15m"): [_bar("rb", 15, BASE + timedelta(minutes=15 * index), "3500") for index in range(6)],
            ("rb", "60m"): [_bar("rb", 60, BASE, "3500"), _bar("rb", 60, BASE + timedelta(minutes=60), "3500")],
        }
        condition = {
            "op": "AND",
            "args": [
                _condition(tf="3m"),
                _condition(tf="15m"),
                _condition(tf="60m"),
            ],
        }
        runtime = _runtime(
            plan=_plan(evaluation=["3m", "15m", "60m"]),
            ir=_ir(
                evaluation=["3m", "15m", "60m"],
                rules=[
                    _rule(
                        timeframes=["3m", "15m", "60m"],
                        evaluate_on=["3m"],
                        conditions=condition,
                    )
                ],
            ),
            bars=bars,
        )
        for (symbol, tf), items in bars.items():
            del symbol, tf
            for bar in items:
                runtime.register_bar(bar)
        # 09:18 时 60m 尚未闭合 → UNKNOWN（不读未来 60m）。
        early = runtime.evaluate_condition(condition, "rb", BASE + timedelta(minutes=18))
        assert early.value == UNKNOWN
        assert early.data_gap is False
        late = runtime.evaluate_condition(condition, "rb", BASE + timedelta(minutes=63))
        assert late.value == TRUE
        assert all(close_ts <= BASE + timedelta(minutes=63) for _, close_ts in late.used_bars)


class TestIsolationAndOwnership:
    def test_multi_symbol_independent_data_gap(self) -> None:
        good = _bar("i", 15, BASE, "800")
        stale = _bar("rb", 15, BASE, "3500")
        bars = {
            ("rb", "15m"): [stale, _bar("rb", 15, BASE + timedelta(hours=3), "3500")],
            ("i", "15m"): [good],
            ("rb", "1m"): _exec_bars("rb"),
            ("i", "1m"): _exec_bars("i", count=20),
        }
        runtime = _runtime(
            plan=_plan(symbols=["rb", "i"]),
            ir=_ir(symbols=["rb", "i"], rules=[_rule(symbols=["rb", "i"])]),
            bars=bars,
        )
        for items in bars.values():
            for bar in items:
                runtime.register_bar(bar)
        # rb 的 15m 最近闭合 09:15，但事件 12:00 已超过 stale_gap → DATA_GAP。
        rb_gap = runtime.evaluate_condition(_condition(tf="15m"), "rb", BASE + timedelta(hours=3))
        assert rb_gap.data_gap is True
        assert rb_gap.value == UNKNOWN
        i_ok = runtime.evaluate_condition(_condition(tf="15m"), "i", BASE + timedelta(minutes=15))
        assert i_ok.value == TRUE
        assert i_ok.data_gap is False

    def test_owner_dedup_and_release(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = _exec_bars(count=20)
        rules = [
            _rule("rule_a", actions=[{"type": "OPEN", "direction": "LONG", "lots": 1}]),
            _rule("rule_b", actions=[{"type": "OPEN", "direction": "LONG", "lots": 1}]),
        ]
        runtime = _runtime(
            plan=_plan(rule_ids=["rule_a", "rule_b"]),
            ir=_ir(rules=rules),
            bars={("rb", "15m"): [signal], ("rb", "1m"): execution},
        )
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "rule_a")
        for bar in execution:
            event_ts = bar.ts + timedelta(minutes=1)
            runtime.advance_to(event_ts)
            runtime.register_bar(bar)
            runtime.on_execution_bar(bar)
        assert runtime.ownership["rb"].rule_id == "rule_a"
        # 规则 b 在 A 持仓期间评估：不得新开（stack=false）。
        runtime.on_signal_bar(signal, "rule_b")
        blocked = [event for event in runtime.events if event.event_type == "POSITION_HELD_BLOCKED"]
        assert blocked and blocked[0].rule_id == "rule_b"
        assert runtime.ownership["rb"].rule_id == "rule_a"
        # 手工平到 0：归属释放，b 之后可以开仓。
        runtime.manual_close("rb")
        assert "rb" not in runtime.ownership
        released = [event for event in runtime.events if event.event_type == "OWNERSHIP_RELEASED"]
        assert released and released[-1].payload["release_reason"] == "FLAT"

    def test_partial_manual_close_keeps_ownership(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = _exec_bars(count=20)
        runtime = _runtime(
            ir=_ir(rules=[_rule(actions=[{"type": "OPEN", "direction": "LONG", "lots": 2}])]),
            bars={("rb", "15m"): [signal], ("rb", "1m"): execution},
        )
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        for bar in execution:
            event_ts = bar.ts + timedelta(minutes=1)
            runtime.advance_to(event_ts)
            runtime.register_bar(bar)
            runtime.on_execution_bar(bar)
        ownership = runtime.ownership["rb"]
        assert ownership.remaining_qty == Decimal("2")
        runtime.manual_close("rb", quantity=Decimal("1"))
        assert runtime.ownership["rb"].remaining_qty == Decimal("1")
        runtime.manual_close("rb")
        assert "rb" not in runtime.ownership


class TestMultiRuleGapRecovery:
    """R-23.2：断线/单品种缺口按 (symbol, rule) 隔离；恢复不补历史、不重复决策。

    用 IR 运行时的事件注入驱动多周期（15m/60m → 1m）多品种（rb/i）多规则：
    - rb 60m 断线只让引用 60m 的 rule_a 进入 DATA_GAP，不阻断同品种 rule_c
      与其他品种 rule_b；
    - 恢复时断线期间的历史 60m bar 视为迟到丢弃（不回溯补决策），第一根新的
      闭合 60m bar 才恢复；重复 final bar/forming bar 不重复决策。
    """

    @staticmethod
    def _register(runtime: IrRuntime, close_ts: datetime, bar: Bar) -> bool:
        runtime.advance_to(close_ts)
        return runtime.register_bar(bar)

    def _gap_runtime(self) -> tuple[IrRuntime, dict[str, Bar]]:
        rb_60 = _bar("rb", 60, BASE, "3500")  # close 10:00
        rb_15_open = _bar("rb", 15, BASE + timedelta(minutes=60), "3500")  # close 10:15
        rb_15_gap = _bar("rb", 15, BASE + timedelta(minutes=180), "3500")  # close 12:15
        rb_15_recover = _bar("rb", 15, BASE + timedelta(minutes=240), "3500")  # close 13:15
        i_15_gap = _bar("i", 15, BASE + timedelta(minutes=180), "800")  # close 12:15
        execution_rb = _exec_bars("rb", count=300)
        execution_i = _exec_bars("i", count=300)
        rules = [
            _rule(
                "rule_a",
                timeframes=["15m", "60m"],
                evaluate_on=["15m"],
                conditions=_condition(tf="60m"),
                actions=[{"type": "SET_PHASE", "value": "TREND"}],
            ),
            _rule(
                "rule_c",
                timeframes=["15m"],
                evaluate_on=["15m"],
                conditions=_condition(tf="15m"),
                actions=[{"type": "SET_PHASE", "value": "RANGE"}],
                symbols=["rb"],
            ),
            _rule(
                "rule_b",
                timeframes=["15m"],
                evaluate_on=["15m"],
                conditions=_condition(tf="15m"),
                actions=[{"type": "OPEN", "direction": "LONG", "lots": 1}],
                symbols=["i"],
            ),
        ]
        runtime = _runtime(
            plan=_plan(
                symbols=["rb", "i"],
                evaluation=["15m", "60m"],
                rule_ids=["rule_a", "rule_c", "rule_b"],
            ),
            ir=_ir(
                symbols=["rb", "i"],
                evaluation=["15m", "60m"],
                rules=rules,
            ),
            bars={
                ("rb", "60m"): [rb_60],
                ("rb", "15m"): [rb_15_open, rb_15_gap, rb_15_recover],
                ("i", "15m"): [i_15_gap],
                ("rb", "1m"): execution_rb,
                ("i", "1m"): execution_i,
            },
        )
        bars = {
            "rb_60": rb_60,
            "rb_15_open": rb_15_open,
            "rb_15_gap": rb_15_gap,
            "rb_15_recover": rb_15_recover,
            "i_15_gap": i_15_gap,
            "i_exec": execution_i[196],  # ts 12:16，rb 缺口期间 i 的下一根执行 bar
        }
        return runtime, bars

    def _drive_to_gap(self) -> tuple[IrRuntime, dict[str, Bar]]:
        runtime, bars = self._gap_runtime()
        # 10:00 注册 60m；10:15 rule_a 用 60m 评估 TRUE，rule_c 用 15m 评估 TRUE。
        self._register(runtime, BASE + timedelta(minutes=60), bars["rb_60"])
        self._register(runtime, BASE + timedelta(minutes=75), bars["rb_15_open"])
        runtime.on_signal_bar(bars["rb_15_open"], "rule_a")
        runtime.on_signal_bar(bars["rb_15_open"], "rule_c")
        # 12:15：rb 60m 已超过 2×60m 未更新 → rule_a DATA_GAP；rule_c 与 i 继续。
        self._register(runtime, BASE + timedelta(minutes=195), bars["rb_15_gap"])
        runtime.on_signal_bar(bars["rb_15_gap"], "rule_a")
        runtime.on_signal_bar(bars["rb_15_gap"], "rule_c")
        self._register(runtime, BASE + timedelta(minutes=195), bars["i_15_gap"])
        runtime.on_signal_bar(bars["i_15_gap"], "rule_b")
        # 12:16：i 的 next_open 执行窗口成交，证明缺口没有阻断其他品种。
        runtime.advance_to(BASE + timedelta(minutes=197))
        runtime.register_bar(bars["i_exec"])
        runtime.on_execution_bar(bars["i_exec"])
        return runtime, bars

    def test_data_gap_is_isolated_per_symbol_and_rule(self) -> None:
        runtime, _bars = self._drive_to_gap()
        gaps = [event for event in runtime.events if event.event_type == "DATA_GAP" and event.rule_id == "rule_a"]
        assert gaps and gaps[-1].symbol == "rb"
        assert gaps[-1].ts == BASE + timedelta(minutes=195)
        # 同品种的另一条规则（只依赖 15m）在缺口时刻仍正常决策。
        rule_c_at_gap = [
            event
            for event in runtime.events
            if event.event_type == "PHASE_CHANGED"
            and event.rule_id == "rule_c"
            and event.ts == BASE + timedelta(minutes=195)
        ]
        assert rule_c_at_gap
        # 缺口规则本身在缺口时刻不执行动作。
        assert not [
            event
            for event in runtime.events
            if event.event_type == "PHASE_CHANGED"
            and event.rule_id == "rule_a"
            and event.ts == BASE + timedelta(minutes=195)
        ]
        # 其他品种照常成交。
        assert [trade["symbol"] for trade in runtime.trades] == ["i"]
        assert set(runtime.ownership) == {"i"}
        assert runtime.lookahead_violations == []

    def test_recovery_drops_backfill_history_and_does_not_revive(self) -> None:
        runtime, bars = self._drive_to_gap()
        # 断线期间真实发生的 60m bar 在恢复后补推：迟到丢弃，不回溯补决策。
        late_history = [
            _bar("rb", 60, BASE + timedelta(minutes=30), "3500"),
            _bar("rb", 60, BASE + timedelta(minutes=60), "3500"),
            _bar("rb", 60, BASE + timedelta(minutes=120), "3500"),
        ]
        for bar in late_history:
            assert runtime.register_bar(bar) is False
        dropped = [event for event in runtime.events if event.event_type == "LATE_BAR_DROPPED"]
        assert len(dropped) >= len(late_history)
        # 迟到 bar 未进入闭合缓存，as-of 只看到断线前与恢复后的真实 bar。
        assert len(runtime._closed[("rb", "60m")]) == 1
        # 恢复后的第一根新闭合 60m bar → 下一根 15m 评估恢复。
        recover_60 = _bar("rb", 60, BASE + timedelta(minutes=180), "3550")
        self._register(runtime, BASE + timedelta(minutes=240), recover_60)
        assert len(runtime._closed[("rb", "60m")]) == 2
        self._register(runtime, BASE + timedelta(minutes=255), bars["rb_15_recover"])
        runtime.on_signal_bar(bars["rb_15_recover"], "rule_a")
        runtime.on_signal_bar(bars["rb_15_recover"], "rule_c")
        recovered = [
            event for event in runtime.events if event.event_type == "DATA_GAP_RECOVERED" and event.rule_id == "rule_a"
        ]
        assert recovered and recovered[-1].ts == BASE + timedelta(minutes=255)
        assert [
            event
            for event in runtime.events
            if event.event_type == "PHASE_CHANGED"
            and event.rule_id == "rule_a"
            and event.ts == BASE + timedelta(minutes=255)
        ]
        # 去重：重复同一根 final 15m bar 不重复决策/事件。
        before = len(
            [event for event in runtime.events if event.event_type == "PHASE_CHANGED" and event.rule_id == "rule_a"]
        )
        assert runtime.register_bar(bars["rb_15_recover"]) is False
        runtime.on_signal_bar(bars["rb_15_recover"], "rule_a")
        assert (
            len(
                [event for event in runtime.events if event.event_type == "PHASE_CHANGED" and event.rule_id == "rule_a"]
            )
            == before
        )
        # 恢复全程仍无未来函数（as-of 断言全部 close_ts <= event_ts）。
        assert runtime.lookahead_checks > 0
        assert runtime.lookahead_violations == []

    def test_recovery_forming_bar_is_not_decided(self) -> None:
        runtime, _bars = self._drive_to_gap()
        recover_60 = _bar("rb", 60, BASE + timedelta(minutes=180), "3550")
        self._register(runtime, BASE + timedelta(minutes=240), recover_60)
        runtime.advance_to(BASE + timedelta(minutes=270))
        forming = _bar("rb", 15, BASE + timedelta(minutes=255), "3500", final=False)
        assert runtime.register_bar(forming) is False
        runtime.on_signal_bar(forming, "rule_c")
        assert not [
            event
            for event in runtime.events
            if event.event_type == "PHASE_CHANGED"
            and event.rule_id == "rule_c"
            and event.ts == BASE + timedelta(minutes=270)
        ]
        # 同一 ts 的 final 到达后才决策（闭合 bar 语义）。
        final = _bar("rb", 15, BASE + timedelta(minutes=255), "3500")
        assert runtime.register_bar(final) is True
        runtime.on_signal_bar(final, "rule_c")
        assert [
            event
            for event in runtime.events
            if event.event_type == "PHASE_CHANGED"
            and event.rule_id == "rule_c"
            and event.ts == BASE + timedelta(minutes=270)
        ]


class TestManualCloseIntentHandling:
    """手工平仓：按 intent_id 精确取消/替代，写事件，不静默 pop。"""

    def _open_runtime(self) -> IrRuntime:
        signal = _bar("rb", 15, BASE, "3500")
        execution = _exec_bars(count=20)
        runtime = _runtime(bars={("rb", "15m"): [signal], ("rb", "1m"): execution})
        _drive_signal(runtime, signal, execution)
        assert runtime.ownership["rb"].rule_id == "s1"
        return runtime

    def _intent(self, action: str, *, intent_id: str, rule_id: str = "s1") -> IrIntent:
        return IrIntent(
            intent_id=intent_id,
            intent_key=intent_id,
            rule_id=rule_id,
            symbol="rb",
            contract="rb2510",
            action=action,
            direction="LONG",
            quantity=Decimal("1"),
            signal_bar_close_ts=BASE + timedelta(minutes=20),
            signal_bar_close=Decimal("3500"),
            signal_timeframe="15m",
            execution_timeframe="1m",
            execution_open_ts=BASE + timedelta(minutes=20),
        )

    def test_manual_close_cancels_pending_open_with_event(self) -> None:
        runtime = self._open_runtime()
        pending_open = self._intent("OPEN", intent_id="intent-pending-open")
        runtime._pending[("rb", "s1")] = pending_open
        runtime.manual_close("rb")
        assert pending_open.status == "CANCELLED"
        assert "rb" not in runtime.ownership
        cancelled = [event for event in runtime.events if event.event_type == "INTENT_CANCELLED"]
        assert cancelled and cancelled[-1].intent_id == "intent-pending-open"
        assert cancelled[-1].payload["cancel_reason"] == "MANUAL_CLOSE"
        assert runtime._pending == {}

    def test_manual_close_supersedes_pending_close_with_event(self) -> None:
        runtime = self._open_runtime()
        pending_close = self._intent("CLOSE", intent_id="intent-pending-close")
        runtime._pending[("rb", "s1")] = pending_close
        runtime.manual_close("rb")
        assert pending_close.status == "SUPERSEDED"
        assert "rb" not in runtime.ownership
        superseded = [event for event in runtime.events if event.event_type == "INTENT_SUPERSEDED"]
        assert superseded and superseded[-1].intent_id == "intent-pending-close"
        assert superseded[-1].payload["superseded_by"] == "manual_close"
        assert runtime._pending == {}

    def test_cancel_old_intent_does_not_remove_replacement(self) -> None:
        """按对象身份移除 pending：旧 intent 的取消不得误删同 key 的新 intent。"""
        runtime = self._open_runtime()
        old = self._intent("CLOSE", intent_id="intent-old")
        new = self._intent("CLOSE", intent_id="intent-new")
        runtime._pending[("rb", "s1")] = old
        runtime._pending[("rb", "s1")] = new
        runtime._cancel(old, "EXECUTION_BAR_MISSING", BASE + timedelta(minutes=20))
        assert runtime._pending[("rb", "s1")] is new
        assert new.status == "PENDING"
        assert old.status == "CANCELLED"


class TestExitAndGapCancellation:
    """INV-EX-05：状态机退出/信号失效/数据缺口只取消 OPEN，CLOSE 保留。"""

    def _machine(self) -> dict[str, Any]:
        return {
            "initial": "FLAT",
            "states": {
                "FLAT": {
                    "on": [
                        {
                            "to": "ARMED",
                            "when": _condition(tf="15m"),
                            "actions": [{"type": "OPEN", "direction": "LONG", "lots": 1}],
                        }
                    ]
                },
                "ARMED": {
                    "on": [
                        {
                            "to": "FLAT",
                            "when": _condition(tf="15m", cmp="LT", value="1000"),
                        }
                    ]
                },
            },
        }

    def _state_runtime(self) -> IrRuntime:
        return _runtime(
            ir=_ir(
                rules=[
                    _rule(
                        actions=[{"type": "NOOP"}],
                        state_machine=self._machine(),
                    )
                ]
            ),
            bars={
                ("rb", "15m"): [
                    _bar("rb", 15, BASE, "3500"),
                    _bar("rb", 15, BASE + timedelta(minutes=15), "500"),
                ],
                ("rb", "1m"): _exec_bars(count=60),
            },
        )

    def test_state_machine_exit_cancels_pending_open(self) -> None:
        runtime = self._state_runtime()
        first = _bar("rb", 15, BASE, "3500")
        second = _bar("rb", 15, BASE + timedelta(minutes=15), "500")
        runtime.register_bar(first)
        runtime.on_signal_bar(first, "s1")
        assert runtime._pending
        runtime.register_bar(second)
        runtime.on_signal_bar(second, "s1")
        assert runtime._pending == {}
        cancelled = [event for event in runtime.events if event.event_type == "INTENT_CANCELLED"]
        assert cancelled and cancelled[-1].payload["cancel_reason"] == "STATE_EXIT"
        assert runtime.cancelled_reasons == {"STATE_EXIT": 1}
        assert runtime._states[("rb", "s1")].machine_state == "FLAT"

    def test_state_machine_exit_keeps_pending_close(self) -> None:
        runtime = self._state_runtime()
        first = _bar("rb", 15, BASE, "3500")
        second = _bar("rb", 15, BASE + timedelta(minutes=15), "500")
        runtime.register_bar(first)
        runtime.on_signal_bar(first, "s1")
        close_intent = IrIntent(
            intent_id="intent-close",
            intent_key="intent-close",
            rule_id="s1",
            symbol="rb",
            contract="rb2510",
            action="CLOSE",
            direction="LONG",
            quantity=Decimal("1"),
            signal_bar_close_ts=BASE + timedelta(minutes=15),
            signal_bar_close=Decimal("3500"),
            signal_timeframe="15m",
            execution_timeframe="1m",
            execution_open_ts=BASE + timedelta(minutes=15),
        )
        runtime._pending[("rb", "s1")] = close_intent
        runtime.register_bar(second)
        runtime.on_signal_bar(second, "s1")
        assert runtime._pending[("rb", "s1")] is close_intent
        assert close_intent.status == "PENDING"
        assert runtime.cancelled_reasons.get("STATE_EXIT") is None

    def test_flat_can_rearm_and_create_new_intent(self) -> None:
        """FLAT 后重新 ARM：退出取消旧 OPEN，但状态机可再次进入 ARMED。"""
        runtime = self._state_runtime()
        first = _bar("rb", 15, BASE, "3500")
        second = _bar("rb", 15, BASE + timedelta(minutes=15), "500")
        third = _bar("rb", 15, BASE + timedelta(minutes=30), "3500")
        runtime.register_bar(first)
        runtime.on_signal_bar(first, "s1")
        old_intent = runtime._pending[("rb", "s1")]
        runtime.register_bar(second)
        runtime.on_signal_bar(second, "s1")
        assert runtime._states[("rb", "s1")].machine_state == "FLAT"
        assert old_intent.status == "CANCELLED"
        runtime.register_bar(third)
        runtime.on_signal_bar(third, "s1")
        new_intent = runtime._pending[("rb", "s1")]
        assert new_intent is not old_intent
        assert new_intent.status == "PENDING"
        assert runtime._states[("rb", "s1")].machine_state == "ARMED"
        transitions = [event for event in runtime.events if event.event_type == "STATE_TRANSITION"]
        assert transitions[-1].payload["to"] == "ARMED"

    def test_condition_false_cancels_pending_open_as_signal_invalidated(self) -> None:
        first = _bar("rb", 15, BASE, "3500")
        second = _bar("rb", 15, BASE + timedelta(minutes=15), "500")
        runtime = _runtime(
            ir=_ir(
                rules=[
                    _rule(
                        conditions=_condition(tf="15m", value="1000"),
                    )
                ]
            ),
            bars={
                ("rb", "15m"): [first, second],
                ("rb", "1m"): _exec_bars(count=60),
            },
        )
        runtime.register_bar(first)
        runtime.on_signal_bar(first, "s1")
        assert runtime._pending
        runtime.register_bar(second)
        runtime.on_signal_bar(second, "s1")
        assert runtime._pending == {}
        cancelled = [event for event in runtime.events if event.event_type == "INTENT_CANCELLED"]
        assert cancelled and cancelled[-1].payload["cancel_reason"] == "SIGNAL_INVALIDATED"
        assert runtime.cancelled_reasons == {"SIGNAL_INVALIDATED": 1}

    def test_data_gap_cancels_pending_open_and_recovery_does_not_revive(self) -> None:
        first = _bar("rb", 15, BASE, "3500")
        second = _bar("rb", 15, BASE + timedelta(hours=3), "3500")
        third = _bar("rb", 15, BASE + timedelta(hours=3, minutes=15), "3500")
        hour_bar = _bar("rb", 60, BASE - timedelta(hours=1), "3500")
        recovery_bar = _bar("rb", 60, BASE + timedelta(hours=2), "3500")
        runtime = _runtime(
            plan=_plan(evaluation=["15m", "60m"]),
            ir=_ir(
                evaluation=["15m", "60m"],
                rules=[
                    _rule(
                        timeframes=["15m", "60m"],
                        evaluate_on=["15m"],
                        conditions=_condition(tf="60m"),
                    )
                ],
            ),
            bars={
                ("rb", "15m"): [first, second, third],
                ("rb", "60m"): [hour_bar, recovery_bar],
                ("rb", "1m"): _exec_bars(count=300),
            },
        )
        runtime.register_bar(hour_bar)
        runtime.register_bar(first)
        runtime.on_signal_bar(first, "s1")
        old_intent = runtime._pending[("rb", "s1")]
        runtime.register_bar(second)
        runtime.on_signal_bar(second, "s1")
        assert runtime._pending == {}
        assert old_intent.status == "CANCELLED"
        assert runtime.cancelled_reasons == {"DATA_GAP": 1}
        assert any(event.event_type == "DATA_GAP" for event in runtime.events)
        # 恢复后重新评估会产生新 intent；旧 intent 仍为 CANCELLED，不得复活。
        runtime.register_bar(recovery_bar)
        runtime.register_bar(third)
        runtime.on_signal_bar(third, "s1")
        assert any(event.event_type == "DATA_GAP_RECOVERED" for event in runtime.events)
        new_intent = runtime._pending[("rb", "s1")]
        assert new_intent is not old_intent
        assert new_intent.intent_id != old_intent.intent_id
        assert old_intent.status == "CANCELLED"

    def test_execution_rechecks_data_gap_before_open(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = _exec_bars(count=40)
        runtime = _runtime(bars={("rb", "15m"): [signal], ("rb", "1m"): execution})
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        intent = runtime._pending[("rb", "s1")]
        # 模拟 data_gap 在 intent 创建后由其他评估周期置位而未被即时取消。
        runtime._states[("rb", "s1")].data_gap = True
        runtime.on_execution_bar(execution[16])
        assert intent.status == "CANCELLED"
        assert runtime.trades == []
        cancelled = [event for event in runtime.events if event.event_type == "INTENT_CANCELLED"]
        assert cancelled and cancelled[-1].payload["cancel_reason"] == "DATA_GAP"


class TestReplaySafety:
    def test_forming_bar_is_not_decided(self) -> None:
        forming = _bar("rb", 15, BASE, "3500", final=False)
        runtime = _runtime(bars={("rb", "15m"): [forming]})
        assert runtime.register_bar(forming) is False
        runtime.on_signal_bar(forming, "s1")
        assert runtime.events == []

    def test_repeated_final_bar_is_not_evaluated_twice(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = _exec_bars(count=20)
        runtime = _runtime(bars={("rb", "15m"): [signal], ("rb", "1m"): execution})
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        runtime.on_signal_bar(signal, "s1")
        created = [event for event in runtime.events if event.event_type == "ACTION_INTENT_CREATED"]
        assert len(created) == 1

    def test_lookahead_violation_raises(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        runtime = _runtime(bars={("rb", "15m"): [signal]})
        event_ts = BASE + timedelta(minutes=15)
        with pytest.raises(LookaheadViolation):
            runtime._record_lookahead(
                event_ts,
                "rb",
                "s1",
                "15m",
                [("15m", event_ts + timedelta(minutes=1))],
            )
        assert runtime.lookahead_violations

    def test_late_bar_is_dropped(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        runtime = _runtime(bars={("rb", "15m"): [signal]})
        runtime.register_bar(signal)
        runtime.advance_to(BASE + timedelta(minutes=45))
        late = _bar("rb", 15, BASE, "3500")
        assert runtime.register_bar(late) is False
        assert any(event.event_type == "LATE_BAR_DROPPED" for event in runtime.events)


class TestProtectiveOrders:
    """IR 回测 stop/take_profit：距离换算绝对价、按 bar 高低触发、报告统计。"""

    def _runtime_with_actions(self, actions: list[dict[str, Any]], *, execution: list[Bar]) -> IrRuntime:
        signal = _bar("rb", 15, BASE, "3500")
        history = [
            _bar("rb", 15, BASE - timedelta(minutes=30), "3480"),
            _bar("rb", 15, BASE - timedelta(minutes=15), "3490"),
        ]
        runtime = _runtime(
            ir=_ir(rules=[_rule(actions=actions)]),
            bars={("rb", "15m"): [*history, signal], ("rb", "1m"): execution},
        )
        for bar in history:
            runtime.register_bar(bar)
        return runtime

    @staticmethod
    def _registration(runtime: IrRuntime) -> dict[str, object]:
        events = [event for event in runtime.events if event.event_type == "PROTECTION_REGISTERED"]
        assert len(events) == 1
        return events[0].payload

    def test_fixed_stop_triggers_on_bar_low(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = [
            _bar("rb", 1, BASE + timedelta(minutes=15), "3500"),
            _bar("rb", 1, BASE + timedelta(minutes=16), "3500"),
            _bar("rb", 1, BASE + timedelta(minutes=17), "3460"),
        ]
        runtime = self._runtime_with_actions(
            [
                {
                    "type": "OPEN",
                    "direction": "LONG",
                    "lots": 1,
                    "stop": {"kind": "FIXED", "value": "20"},
                }
            ],
            execution=execution,
        )
        _drive_signal(runtime, signal, execution)
        assert runtime.protection_stats["registered_stop"] == 1
        assert runtime.protection_stats["triggered_stop"] == 1
        assert "rb" not in runtime.ownership
        close = [trade for trade in runtime.trades if trade["offset"] == "CLOSE"]
        assert close and close[0]["protection"] == "STOP_LOSS"
        assert close[0]["price"] == Decimal("3460")  # 跳空按开盘价，不优于触发价
        executed = [
            event
            for event in runtime.events
            if event.event_type == "INTENT_EXECUTED" and event.payload.get("protection")
        ]
        assert executed and executed[-1].payload["protection"] == "STOP_LOSS"

    def test_fixed_take_profit_triggers_on_bar_high(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = [
            _bar("rb", 1, BASE + timedelta(minutes=15), "3500"),
            _bar("rb", 1, BASE + timedelta(minutes=16), "3500"),
            _bar("rb", 1, BASE + timedelta(minutes=17), "3610"),
        ]
        runtime = self._runtime_with_actions(
            [
                {
                    "type": "OPEN",
                    "direction": "LONG",
                    "lots": 1,
                    "take_profit": {"kind": "FIXED", "value": "100"},
                }
            ],
            execution=execution,
        )
        _drive_signal(runtime, signal, execution)
        assert runtime.protection_stats["registered_take_profit"] == 1
        assert runtime.protection_stats["triggered_take_profit"] == 1
        assert "rb" not in runtime.ownership
        close = [trade for trade in runtime.trades if trade["offset"] == "CLOSE"]
        assert close and close[0]["protection"] == "TAKE_PROFIT"
        assert close[0]["price"] == Decimal("3610")

    @pytest.mark.parametrize(
        ("take_profit", "stop", "distance"),
        [
            ({"kind": "ATR", "mult": "2", "tf": "15m", "period": 2}, None, Decimal("30")),
            ({"kind": "PERCENT", "value": "2"}, None, Decimal("70.02")),
            ({"kind": "TICKS", "value": "30"}, None, Decimal("30")),
            ({"kind": "FIXED", "value": "100"}, None, Decimal("100")),
            (
                {"kind": "RR", "mult": "2"},
                {"kind": "FIXED", "value": "20"},
                Decimal("40"),
            ),
        ],
    )
    def test_take_profit_kinds_register_absolute_price(
        self, take_profit: dict[str, Any], stop: dict[str, Any] | None, distance: Decimal
    ) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = [
            _bar("rb", 1, BASE + timedelta(minutes=15), "3500"),
            _bar("rb", 1, BASE + timedelta(minutes=16), "3500"),
        ]
        action: dict[str, Any] = {
            "type": "OPEN",
            "direction": "LONG",
            "lots": 1,
            "take_profit": take_profit,
        }
        if stop is not None:
            action["stop"] = stop
        runtime = self._runtime_with_actions([action], execution=execution)
        _drive_signal(runtime, signal, execution)
        assert runtime.protection_stats["registered_take_profit"] == 1
        assert runtime.protection_stats["rejected"] == 0
        payload = self._registration(runtime)
        fill = next(trade["price"] for trade in runtime.trades if trade["offset"] == "OPEN")
        assert payload["take_profit_kind"] == take_profit["kind"]
        assert Decimal(str(payload["take_profit_price"])) == fill + distance

    def test_short_take_profit_subtracts_distance(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = [
            _bar("rb", 1, BASE + timedelta(minutes=15), "3500"),
            _bar("rb", 1, BASE + timedelta(minutes=16), "3500"),
        ]
        runtime = self._runtime_with_actions(
            [
                {
                    "type": "OPEN",
                    "direction": "SHORT",
                    "lots": 1,
                    "take_profit": {"kind": "FIXED", "value": "100"},
                }
            ],
            execution=execution,
        )
        _drive_signal(runtime, signal, execution)
        payload = self._registration(runtime)
        fill = next(trade["price"] for trade in runtime.trades if trade["offset"] == "OPEN")
        # 空头卖出价 = 开盘 − 1 tick；止盈必须向下减距离。
        assert fill == Decimal("3499")
        assert Decimal(str(payload["take_profit_price"])) == fill - Decimal("100")

    def test_rr_without_valid_stop_distance_is_rejected(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = [
            _bar("rb", 1, BASE + timedelta(minutes=15), "3500"),
            _bar("rb", 1, BASE + timedelta(minutes=16), "3500"),
        ]
        # 无历史 bar：ATR 距离为 0，RR 无从推导 → 拒绝而不是按绝对价兜底。
        runtime = _runtime(
            ir=_ir(
                rules=[
                    _rule(
                        actions=[
                            {
                                "type": "OPEN",
                                "direction": "LONG",
                                "lots": 1,
                                "stop": {"kind": "ATR", "mult": "2", "tf": "15m"},
                                "take_profit": {"kind": "RR", "mult": "2"},
                            }
                        ]
                    )
                ]
            ),
            bars={("rb", "15m"): [signal], ("rb", "1m"): execution},
        )
        _drive_signal(runtime, signal, execution)
        assert runtime.protection_stats["registered_stop"] == 0
        assert runtime.protection_stats["registered_take_profit"] == 0
        assert runtime.protection_stats["rejected"] == 1

    def test_take_profit_wrong_direction_is_rejected(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        bar = _bar("rb", 1, BASE + timedelta(minutes=15), "3500")
        runtime = _runtime(bars={("rb", "15m"): [signal], ("rb", "1m"): [bar]})
        # validator 已拒绝负距离；这里验证运行时对任何非正/反向结果 fail-closed。
        intent = IrIntent(
            intent_id="bad-tp",
            intent_key="bad-tp",
            rule_id="s1",
            symbol="rb",
            contract="rb2510",
            action="OPEN",
            direction="LONG",
            quantity=Decimal("1"),
            signal_bar_close_ts=BASE + timedelta(minutes=15),
            signal_bar_close=Decimal("3500"),
            signal_timeframe="15m",
            execution_timeframe="1m",
            execution_open_ts=BASE + timedelta(minutes=16),
            take_profit={"kind": "FIXED", "value": "-20"},
        )
        runtime._register_protections(intent, Decimal("3500"), bar)
        assert runtime.protection_stats["registered_take_profit"] == 0
        assert runtime.protection_stats["rejected"] == 1
        assert "rb" not in runtime._protections

    def test_atr_stop_uses_only_closed_history(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = [
            _bar("rb", 1, BASE + timedelta(minutes=15), "3500"),
            _bar("rb", 1, BASE + timedelta(minutes=16), "3500"),
        ]
        runtime = self._runtime_with_actions(
            [
                {
                    "type": "OPEN",
                    "direction": "LONG",
                    "lots": 1,
                    "stop": {"kind": "ATR", "mult": "2", "tf": "15m", "period": 2},
                }
            ],
            execution=execution,
        )
        _drive_signal(runtime, signal, execution)
        assert runtime.protection_stats["registered_stop"] == 1
        assert runtime.lookahead_violations == []
        # 信号 bar 收盘 09:15 已包含在 ATR 中，但不得读取未来 15m bar。
        assert all(
            event.bar_close_ts is None or event.bar_close_ts <= BASE + timedelta(minutes=17) for event in runtime.events
        )


class TestActionsAndTimeline:
    def test_cancel_action_cancels_pending(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = _exec_bars(count=20)
        runtime = _runtime(bars={("rb", "15m"): [signal], ("rb", "1m"): execution})
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        assert runtime._pending
        state = runtime._states[("rb", "s1")]
        event_ts = BASE + timedelta(minutes=15)
        runtime._execute_trade_action(
            {"type": "CANCEL", "scope": "rule"},
            state,
            runtime._rules["s1"],
            "rb",
            signal,
            "15m",
            event_ts,
        )
        cancelled = [event for event in runtime.events if event.event_type == "INTENT_CANCELLED"]
        assert cancelled and cancelled[0].payload["cancel_reason"] == "ACTION_CANCEL"

    def test_state_machine_transition_and_phase_events(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        machine = {
            "initial": "FLAT",
            "states": {
                "FLAT": {
                    "on": [
                        {
                            "to": "ARMED",
                            "when": _condition(tf="15m"),
                            "actions": [{"type": "SET_PHASE", "value": "armed"}],
                        }
                    ]
                },
                "ARMED": {
                    "on": [
                        {
                            "to": "FLAT",
                            "when": _condition(tf="15m", cmp="LT", value="0"),
                        }
                    ]
                },
            },
        }
        runtime = _runtime(
            ir=_ir(
                rules=[
                    _rule(
                        state_machine=machine,
                        actions=[{"type": "NOOP"}],
                    )
                ]
            ),
            bars={("rb", "15m"): [signal]},
        )
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        event_types = [event.event_type for event in runtime.events]
        assert "STATE_TRANSITION" in event_types
        assert "PHASE_CHANGED" in event_types
        transition = next(event for event in runtime.events if event.event_type == "STATE_TRANSITION")
        assert transition.payload["from"] == "FLAT"
        assert transition.payload["to"] == "ARMED"
        assert transition.machine_state == "ARMED"

    def test_timeline_events_have_stable_schema_and_seq(self) -> None:
        signal = _bar("rb", 15, BASE, "3500")
        execution = _exec_bars(count=20)
        runtime = _runtime(bars={("rb", "15m"): [signal], ("rb", "1m"): execution})
        _drive_signal(runtime, signal, execution)
        seqs = [event.seq for event in runtime.events]
        assert seqs == list(range(1, len(seqs) + 1))
        types = {event.event_type for event in runtime.events}
        assert {"CONDITION_TRUE", "ACTION_INTENT_CREATED", "INTENT_EXECUTED", "OWNERSHIP_ACQUIRED"} <= types
        row = runtime.events[0].to_dict()
        assert {
            "seq",
            "event_type",
            "severity",
            "ts",
            "bar_close_ts",
            "symbol",
            "rule_id",
            "timeframe",
            "machine_state",
            "phase",
            "intent_id",
            "intent_status",
            "payload",
            "payload_json",
            "reason",
        } <= set(row)


def test_ir_contract_rejects_true_policy() -> None:
    ir = _ir()
    ir["position_policy"]["stack"] = True
    with pytest.raises(StrategyContractViolation) as excinfo:
        validate_ir(ir, plan=_plan())
    assert excinfo.value.code == "IR_POLICY_UNSUPPORTED"


def test_ir_partial_close_lots_reduces_ownership_and_keeps_remainder() -> None:
    """B-01 IR：OPEN 3 → CLOSE lots=2 后 ownership 剩 1，后续可继续平。"""
    machine = {
        "initial": "FLAT",
        "states": {
            "FLAT": {
                "on": [
                    {
                        "to": "ARMED",
                        "when": _condition(tf="15m"),
                        "actions": [{"type": "OPEN", "direction": "LONG", "lots": 3}],
                    }
                ]
            },
            "ARMED": {
                "on": [
                    {
                        "to": "ARMED",
                        "when": _condition(tf="15m"),
                        "actions": [{"type": "CLOSE", "scope": "rule", "lots": 2}],
                    },
                    {
                        "to": "FLAT",
                        "when": _condition(tf="15m", cmp="LT", value="0"),
                    },
                ]
            },
        },
    }
    signal1 = _bar("rb", 15, BASE, "3500")
    signal2 = _bar("rb", 15, BASE + timedelta(minutes=30), "3510")
    execution = _exec_bars(count=60)
    runtime = _runtime(
        ir=_ir(rules=[_rule(actions=[{"type": "NOOP"}], state_machine=machine)]),
        bars={("rb", "15m"): [signal1, signal2], ("rb", "1m"): execution},
    )
    runtime.register_bar(signal1)
    runtime.on_signal_bar(signal1, "s1")
    for bar in [item for item in execution if item.ts <= BASE + timedelta(minutes=17)]:
        runtime.advance_to(bar.ts + timedelta(minutes=bar.interval_minutes))
        runtime.register_bar(bar)
        runtime.on_execution_bar(bar)
    assert runtime.ownership["rb"].remaining_qty == Decimal("3")

    runtime.register_bar(signal2)
    runtime.on_signal_bar(signal2, "s1")
    for bar in [item for item in execution if item.ts > BASE + timedelta(minutes=17)]:
        runtime.advance_to(bar.ts + timedelta(minutes=bar.interval_minutes))
        runtime.register_bar(bar)
        runtime.on_execution_bar(bar)
    assert runtime.ownership["rb"].remaining_qty == Decimal("1")
    closes = [trade for trade in runtime.trades if trade["offset"] == "CLOSE"]
    assert len(closes) == 1
    assert closes[0]["quantity"] == Decimal("2")


def test_ir_partial_close_over_position_is_rejected_without_touching_ownership() -> None:
    """B-01 IR：CLOSE lots 超过 ownership.remaining_qty → INTENT_REJECTED，仓位不变。"""
    machine = {
        "initial": "FLAT",
        "states": {
            "FLAT": {
                "on": [
                    {
                        "to": "ARMED",
                        "when": _condition(tf="15m"),
                        "actions": [{"type": "OPEN", "direction": "LONG", "lots": 3}],
                    }
                ]
            },
            "ARMED": {
                "on": [
                    {
                        "to": "ARMED",
                        "when": _condition(tf="15m"),
                        "actions": [{"type": "CLOSE", "scope": "rule", "lots": 5}],
                    },
                    {
                        "to": "FLAT",
                        "when": _condition(tf="15m", cmp="LT", value="0"),
                    },
                ]
            },
        },
    }
    signal1 = _bar("rb", 15, BASE, "3500")
    signal2 = _bar("rb", 15, BASE + timedelta(minutes=30), "3510")
    execution = _exec_bars(count=60)
    runtime = _runtime(
        ir=_ir(rules=[_rule(actions=[{"type": "NOOP"}], state_machine=machine)]),
        bars={("rb", "15m"): [signal1, signal2], ("rb", "1m"): execution},
    )
    runtime.register_bar(signal1)
    runtime.on_signal_bar(signal1, "s1")
    for bar in [item for item in execution if item.ts <= BASE + timedelta(minutes=17)]:
        runtime.advance_to(bar.ts + timedelta(minutes=bar.interval_minutes))
        runtime.register_bar(bar)
        runtime.on_execution_bar(bar)
    assert runtime.ownership["rb"].remaining_qty == Decimal("3")

    runtime.register_bar(signal2)
    runtime.on_signal_bar(signal2, "s1")
    rejected = [
        event
        for event in runtime.events
        if event.event_type == "INTENT_REJECTED" and event.payload.get("error_code") == "QUANTITY_EXCEEDS_POSITION"
    ]
    assert len(rejected) == 1
    assert rejected[0].payload == {
        "action": "CLOSE",
        "error_code": "QUANTITY_EXCEEDS_POSITION",
        "requested_lots": "5",
        "remaining_qty": "3",
    }
    assert runtime.ownership["rb"].remaining_qty == Decimal("3")
    assert [trade for trade in runtime.trades if trade["offset"] == "CLOSE"] == []
