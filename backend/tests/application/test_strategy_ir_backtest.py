"""IR 回测引擎与报告：事件排序、多周期、时间线摘要、lookahead（B8-B）。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from futures_trading.common.instrument_registry import get_instrument
from futures_trading.common.market_data_dto import Bar
from futures_trading.trading.application.strategy.backtest.ir_backtest import (
    EXECUTION_PRICE_SOURCE,
    EXECUTION_TTL,
    IR_ENGINE_VERSION,
    IrBacktestConfig,
    IrBacktestEngine,
    IrBacktestResult,
    build_ir_report,
)
from futures_trading.trading.application.strategy.live.strategy_ir_runtime import IrRuntime
from futures_trading.trading.domain.strategy_ir.validator import validate_ir
from tests.support.cost import legacy_cost_model

BASE = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)


def _bar(symbol: str, minutes: int, ts: datetime, price: str, *, volume: str = "100") -> Bar:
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
        contract=f"{symbol}2510",
    )


def _plan(
    *,
    symbols: list[str] | None = None,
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
                "name": f"规则 {rule_id}",
                "summary": "演示规则",
                "execution": {"timeframe": execution, "mode": "next_open"},
            }
            for rule_id in rule_ids
        ],
    }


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
        "rules": rules
        or [
            {
                "id": "s1",
                "timeframes": evaluation,
                "evaluate_on": [evaluation[0]],
                "conditions": {
                    "op": "CMP",
                    "left": {"kind": "BAR_FIELD", "field": "close", "tf": evaluation[-1]},
                    "cmp": "GT",
                    "right": {"kind": "CONST", "value": "0"},
                },
                "actions": [{"type": "OPEN", "direction": "LONG", "lots": 1}],
                "execution": {"mode": "next_open"},
                "cooldown": {"after_open_bars": 0, "after_close_bars": 0, "scope": "entry"},
                "params": {},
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


def _run(
    plan: dict[str, Any],
    ir: dict[str, Any],
    bars: dict[tuple[str, str], list[Bar]],
) -> IrBacktestResult:
    normalized = validate_ir(ir, plan=plan).normalized_ir
    symbols = [str(symbol) for symbol in normalized["universe"]["symbols"]]
    runtime = IrRuntime(
        instance_id="bt-ir-engine",
        ir=normalized,
        plan=plan,
        bars=bars,
        instruments={symbol: get_instrument(symbol) for symbol in symbols},
        initial_capital=Decimal("1000000"),
        risk_per_trade_pct=Decimal("0.01"),
        cost_model=legacy_cost_model(symbols=tuple(symbols)),
    )
    return IrBacktestEngine(runtime, bars).run()


def _one_minute_bars(symbol: str = "rb", count: int = 40) -> list[Bar]:
    return [
        _bar(symbol, 1, BASE + timedelta(minutes=index), str(3500 + index))
        for index in range(count)
    ]


class TestEngine:
    def test_15m_to_3m_runs_and_reports_contract(self) -> None:
        plan = _plan(execution="3m")
        ir = _ir(execution="3m")
        bars = {
            ("rb", "15m"): [_bar("rb", 15, BASE, "3500")],
            ("rb", "3m"): [
                _bar("rb", 3, BASE + timedelta(minutes=3 * index), str(3500 + index))
                for index in range(10)
            ],
        }
        result = _run(plan, ir, bars)
        report = build_ir_report(
            config=IrBacktestConfig(run_id="r1", plan=plan, ir=validate_ir(ir, plan=plan).normalized_ir),
            result=result,
        )
        assert report.config["kind"] == "IR"
        assert report.config["engine_version"] == IR_ENGINE_VERSION
        assert report.config["execution_ttl"] == EXECUTION_TTL == "none"
        assert report.config["execution_price_source"] == EXECUTION_PRICE_SOURCE == "bar_open"
        assert report.config["timeframes"] == {"evaluation": ["15m"], "execution": "3m"}
        assert report.config["rules"][0]["id"] == "s1"
        assert report.config["lookahead_check"]["status"] == "PASS"
        assert report.config["lookahead_check"]["checks"] > 0
        assert report.config["plan_hash"]
        assert report.config["compiled_hash"]
        assert report.timeline
        assert result.trades[0]["ts"] == BASE + timedelta(minutes=18)

    def test_execution_fill_precedes_signal_on_same_close_ts(self) -> None:
        # 3m 信号 + 3m 执行：09:00 bar 收盘 09:03 产生 intent；next_open 取
        # 严格晚于 09:03 的执行 bar（09:06 开盘，09:09 收盘成交），同一 close_ts
        # 先执行成交再评估信号。
        plan = _plan(execution="3m", evaluation=["3m"])
        ir = _ir(execution="3m", evaluation=["3m"])
        bars = {
            ("rb", "3m"): [
                _bar("rb", 3, BASE + timedelta(minutes=3 * index), str(3500 + index))
                for index in range(8)
            ]
        }
        result = _run(plan, ir, bars)
        executed = [event for event in result.events if event.event_type == "INTENT_EXECUTED"]
        blocked = [event for event in result.events if event.event_type == "POSITION_HELD_BLOCKED"]
        assert executed and blocked
        assert executed[0].ts == BASE + timedelta(minutes=9)
        # 执行窗口只认严格晚于信号的执行 bar；挂起期间后续信号只记 blocked，
        # 不产生第二笔开仓。
        assert len([trade for trade in result.trades if trade["offset"] == "OPEN"]) == 1

    def test_1h_15m_3m_cascade_only_triggers_after_all_closed(self) -> None:
        bars = {
            ("rb", "3m"): [
                _bar("rb", 3, BASE + timedelta(minutes=3 * index), str(3500 + index))
                for index in range(30)
            ],
            ("rb", "15m"): [
                _bar("rb", 15, BASE + timedelta(minutes=15 * index), "3500")
                for index in range(6)
            ],
            ("rb", "60m"): [
                _bar("rb", 60, BASE, "3500"),
                _bar("rb", 60, BASE + timedelta(minutes=60), "3500"),
            ],
        }
        condition = {
            "op": "AND",
            "args": [
                {
                    "op": "CMP",
                    "left": {"kind": "BAR_FIELD", "field": "close", "tf": "3m"},
                    "cmp": "GT",
                    "right": {"kind": "CONST", "value": "0"},
                },
                {
                    "op": "CMP",
                    "left": {"kind": "BAR_FIELD", "field": "close", "tf": "15m"},
                    "cmp": "GT",
                    "right": {"kind": "CONST", "value": "0"},
                },
                {
                    "op": "CMP",
                    "left": {"kind": "BAR_FIELD", "field": "close", "tf": "60m"},
                    "cmp": "GT",
                    "right": {"kind": "CONST", "value": "0"},
                },
            ],
        }
        evaluation = ["3m", "15m", "60m"]
        rule = {
            "id": "cascade",
            "timeframes": evaluation,
            "evaluate_on": ["3m", "15m", "60m"],
            "conditions": condition,
            "actions": [{"type": "OPEN", "direction": "LONG", "lots": 1}],
            "execution": {"mode": "next_open"},
            "cooldown": {"after_open_bars": 0, "after_close_bars": 0, "scope": "entry"},
            "params": {},
        }
        plan = _plan(execution="3m", evaluation=evaluation, rule_ids=["cascade"])
        ir = _ir(execution="3m", evaluation=evaluation, rules=[rule])
        result = _run(plan, ir, bars)
        assert result.lookahead_violations == []
        first_signal = next(
            event for event in result.events if event.event_type == "CONDITION_TRUE"
        )
        # 60m 第一根 10:00 才闭合，因此首个 CONDITION_TRUE 不可能早于 10:00。
        assert first_signal.ts >= BASE + timedelta(minutes=60)
        assert result.trades

    def test_multi_symbol_runs_independently(self) -> None:
        evaluation = ["15m"]
        plan = _plan(symbols=["rb", "i"], evaluation=evaluation, rule_ids=["s1"])
        ir = _ir(symbols=["rb", "i"], evaluation=evaluation)
        bars = {
            ("rb", "15m"): [_bar("rb", 15, BASE, "3500")],
            ("i", "15m"): [_bar("i", 15, BASE, "800")],
            ("rb", "1m"): _one_minute_bars("rb"),
            ("i", "1m"): _one_minute_bars("i"),
        }
        result = _run(plan, ir, bars)
        assert {trade["symbol"] for trade in result.trades} == {"rb", "i"}
        # 每个品种独立 ownership；平 rb 不影响 i。
        assert all(event.symbol in {"rb", "i"} for event in result.events)


    def test_data_gap_on_one_symbol_does_not_stop_others(self) -> None:
        evaluation = ["3m", "15m"]
        rule = {
            "id": "s1",
            "timeframes": evaluation,
            "evaluate_on": ["3m"],
            "conditions": {
                "op": "CMP",
                "left": {"kind": "BAR_FIELD", "field": "close", "tf": "15m"},
                "cmp": "GT",
                "right": {"kind": "CONST", "value": "0"},
            },
            "actions": [{"type": "OPEN", "direction": "LONG", "lots": 1}],
            "execution": {"mode": "next_open"},
            "cooldown": {"after_open_bars": 0, "after_close_bars": 0, "scope": "entry"},
            "params": {},
        }
        plan = _plan(symbols=["rb", "i"], evaluation=evaluation, rule_ids=["s1"])
        ir = _ir(symbols=["rb", "i"], evaluation=evaluation, rules=[rule])
        bars = {
            # rb 15m 中间缺口 2h45 > stale_gap(30m) → DATA_GAP；i 正常。
            ("rb", "15m"): [
                _bar("rb", 15, BASE, "3500"),
                _bar("rb", 15, BASE + timedelta(hours=3), "3500"),
            ],
            ("i", "15m"): [
                _bar("i", 15, BASE + timedelta(minutes=15 * index), "800")
                for index in range(4)
            ],
            ("rb", "3m"): [
                _bar("rb", 3, BASE + timedelta(minutes=3 * index), str(3500 + index))
                for index in range(22)
            ],
            ("i", "3m"): [
                _bar("i", 3, BASE + timedelta(minutes=3 * index), str(800 + index))
                for index in range(22)
            ],
            ("rb", "1m"): _one_minute_bars("rb", count=70),
            ("i", "1m"): _one_minute_bars("i", count=70),
        }
        result = _run(plan, ir, bars)
        gaps = [event for event in result.events if event.event_type == "DATA_GAP"]
        assert gaps and all(event.symbol == "rb" for event in gaps)
        # 全局事件循环继续：i 仍能产生信号/成交。
        assert any(trade["symbol"] == "i" for trade in result.trades)


class TestReport:
    def test_lookahead_failure_marks_report_failed(self) -> None:
        plan = _plan()
        normalized = validate_ir(_ir(), plan=plan).normalized_ir
        result = IrBacktestResult(
            equity_curve=[(BASE, Decimal("1000000"))],
            final_equity=Decimal("1000000"),
            lookahead_checks=3,
            lookahead_violations=[
                {
                    "symbol": "rb",
                    "rule_id": "s1",
                    "timeframe": "15m",
                    "event_ts": BASE,
                    "bar_close_ts": BASE + timedelta(minutes=15),
                }
            ],
        )
        report = build_ir_report(
            config=IrBacktestConfig(run_id="r-fail", plan=plan, ir=normalized),
            result=result,
        )
        assert report.config["lookahead_check"]["status"] == "FAIL"
        assert report.config["lookahead_check"]["violations"]

    def test_timeline_summary_counts(self) -> None:
        plan = _plan(execution="3m")
        ir = _ir(execution="3m")
        bars = {
            ("rb", "15m"): [_bar("rb", 15, BASE, "3500")],
            ("rb", "3m"): [
                _bar("rb", 3, BASE + timedelta(minutes=3 * index), str(3500 + index))
                for index in range(10)
            ],
        }
        result = _run(plan, ir, bars)
        report = build_ir_report(
            config=IrBacktestConfig(run_id="r2", plan=plan, ir=validate_ir(ir, plan=plan).normalized_ir),
            result=result,
        )
        summary = report.config["timeline_summary"]
        assert summary["event_count"] == len(report.timeline)
        assert summary["counts"]["INTENT_EXECUTED"] == 1
        assert summary["intent_counts"]["EXECUTED"] == 1
        assert report.config["intent_cancelled_reason"] == {}

    def test_protective_orders_are_reported_as_effective(self) -> None:
        plan = _plan()
        ir = _ir(
            rules=[
                {
                    "id": "s1",
                    "timeframes": ["15m"],
                    "evaluate_on": ["15m"],
                    "conditions": {
                        "op": "CMP",
                        "left": {"kind": "BAR_FIELD", "field": "close", "tf": "15m"},
                        "cmp": "GT",
                        "right": {"kind": "CONST", "value": "0"},
                    },
                    "actions": [
                        {
                            "type": "OPEN",
                            "direction": "LONG",
                            "lots": 1,
                            "stop": {"kind": "FIXED", "value": "20"},
                            "take_profit": {"kind": "FIXED", "value": "100"},
                        }
                    ],
                    "execution": {"mode": "next_open"},
                    "cooldown": {"after_open_bars": 0, "after_close_bars": 0, "scope": "entry"},
                    "params": {},
                }
            ]
        )
        bars = {
            ("rb", "15m"): [_bar("rb", 15, BASE, "3500")],
            ("rb", "1m"): [
                # 信号 15m close=BASE+15；next_open 必须取严格晚于它的 bar。
                _bar("rb", 1, BASE + timedelta(minutes=16), "3500"),
                _bar("rb", 1, BASE + timedelta(minutes=17), "3610"),
            ],
        }
        result = _run(plan, ir, bars)
        report = build_ir_report(
            config=IrBacktestConfig(run_id="r-protect", plan=plan, ir=validate_ir(ir, plan=plan).normalized_ir),
            result=result,
        )
        protective = report.config["protective_orders"]
        assert protective["enabled"] is True
        assert protective["registered_stop"] == 1
        assert protective["registered_take_profit"] == 1
        assert protective["triggered_take_profit"] == 1
        assert protective["mode"] == "bar_high_low"
        assert protective["take_profit_basis"] == "fill_price"
        assert protective["rejected"] == 0
        assert report.config["lookahead_check"]["status"] == "PASS"
        close_trade = next(trade for trade in report.trades if trade["offset"] == "CLOSE")
        assert close_trade["protection"] == "TAKE_PROFIT"

    def test_rejected_take_profit_is_reported(self) -> None:
        """RR 的 stop 距离不可得：不注册止盈，报告 rejected 可见。"""
        plan = _plan()
        ir = _ir(
            rules=[
                {
                    "id": "s1",
                    "timeframes": ["15m"],
                    "evaluate_on": ["15m"],
                    "conditions": {
                        "op": "CMP",
                        "left": {"kind": "BAR_FIELD", "field": "close", "tf": "15m"},
                        "cmp": "GT",
                        "right": {"kind": "CONST", "value": "0"},
                    },
                    "actions": [
                        {
                            "type": "OPEN",
                            "direction": "LONG",
                            "lots": 1,
                            "stop": {"kind": "ATR", "mult": "2", "tf": "15m"},
                            "take_profit": {"kind": "RR", "mult": "2"},
                        }
                    ],
                    "execution": {"mode": "next_open"},
                    "cooldown": {
                        "after_open_bars": 0,
                        "after_close_bars": 0,
                        "scope": "entry",
                    },
                    "params": {},
                }
            ]
        )
        bars = {
            ("rb", "15m"): [_bar("rb", 15, BASE, "3500")],
            ("rb", "1m"): [
                _bar("rb", 1, BASE + timedelta(minutes=16), "3500"),
                _bar("rb", 1, BASE + timedelta(minutes=17), "3500"),
            ],
        }
        result = _run(plan, ir, bars)
        report = build_ir_report(
            config=IrBacktestConfig(
                run_id="r-protect-reject",
                plan=plan,
                ir=validate_ir(ir, plan=plan).normalized_ir,
            ),
            result=result,
        )
        protective = report.config["protective_orders"]
        assert protective["registered_stop"] == 0
        assert protective["registered_take_profit"] == 0
        assert protective["triggered_take_profit"] == 0
        assert protective["rejected"] == 1
        assert protective["enabled"] is False


class TestNextOpenByActualBarSequence:
    """next_open 必须按实际执行 bar 序列查找，不能用分钟整除。"""

    def test_lunch_break_uses_first_bar_after_signal(self) -> None:
        lunch = datetime(2026, 1, 5, 11, 15, tzinfo=UTC)
        plan = _plan()
        ir = _ir()
        bars = {
            ("rb", "15m"): [_bar("rb", 15, lunch, "3500")],
            ("rb", "1m"): [
                _bar("rb", 1, lunch + timedelta(minutes=13), "3500"),
                _bar("rb", 1, lunch + timedelta(minutes=14), "3500"),
                _bar("rb", 1, lunch + timedelta(minutes=105), "3600"),
                _bar("rb", 1, lunch + timedelta(minutes=106), "3610"),
            ],
        }
        result = _run(plan, ir, bars)
        assert result.trades
        trade = result.trades[0]
        assert trade["offset"] == "OPEN"
        # 信号 close=11:30，下一根实际执行 bar 是 13:00（午休后），不是 11:31。
        assert trade["ts"] == lunch + timedelta(minutes=105)
        assert trade["bar_ts"] == lunch + timedelta(minutes=105)
        assert result.intent_cancelled_reason == {}

    def test_night_session_uses_first_bar_after_day_close(self) -> None:
        day_close_signal = datetime(2026, 1, 5, 14, 45, tzinfo=UTC)
        plan = _plan()
        ir = _ir()
        bars = {
            ("rb", "15m"): [_bar("rb", 15, day_close_signal, "3500")],
            ("rb", "1m"): [
                _bar("rb", 1, day_close_signal + timedelta(minutes=13), "3500"),
                _bar("rb", 1, day_close_signal + timedelta(minutes=14), "3500"),
                _bar("rb", 1, day_close_signal + timedelta(minutes=375), "3600"),
                _bar("rb", 1, day_close_signal + timedelta(minutes=376), "3610"),
            ],
        }
        result = _run(plan, ir, bars)
        assert result.trades
        assert result.trades[0]["ts"] == day_close_signal + timedelta(minutes=375)
        assert result.intent_cancelled_reason == {}

    def test_no_next_execution_bar_cancels_intent(self) -> None:
        final_signal = datetime(2026, 1, 5, 14, 45, tzinfo=UTC)
        plan = _plan()
        ir = _ir()
        bars = {
            ("rb", "15m"): [_bar("rb", 15, final_signal, "3500")],
            ("rb", "1m"): [
                _bar("rb", 1, final_signal + timedelta(minutes=14), "3500"),
            ],
        }
        result = _run(plan, ir, bars)
        assert result.trades == []
        assert result.intent_cancelled_reason.get("EXECUTION_BAR_MISSING") == 1

    def test_report_records_param_snapshot(self) -> None:
        plan = _plan()
        ir = _ir()
        ir["params_schema"] = {
            "fast": {"label": "快线周期", "type": "int", "default": 20, "min": 2}
        }
        ir["params"] = {"fast": 20}
        bars = {
            ("rb", "15m"): [_bar("rb", 15, BASE, "3500")],
            ("rb", "1m"): _one_minute_bars("rb", count=3),
        }
        result = _run(plan, ir, bars)
        normalized = validate_ir(ir, plan=plan).normalized_ir
        report = build_ir_report(
            config=IrBacktestConfig(run_id="r-params", plan=plan, ir=normalized),
            result=result,
        )
        assert report.config["params"] == {"fast": 20}
        assert report.config["params_schema"]["fast"]["label"] == "快线周期"
        assert report.config["rule_params"]["s1"] == {}
