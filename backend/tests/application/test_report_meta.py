"""报告 meta（R-11.12 / 批次 3 A4）：周期推导与换月三态统一契约。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from futures_trading.common.instrument_registry import get_instrument
from futures_trading.common.market_data_dto import Bar
from futures_trading.trading.application.strategy.backtest.engine import BacktestConfig, BacktestResult
from futures_trading.trading.application.strategy.backtest.ir_backtest import (
    IrBacktestConfig,
    IrBacktestResult,
    build_ir_report,
)
from futures_trading.trading.application.strategy.backtest.report_meta import (
    ROLL_REASON_DISABLED,
    ROLL_REASON_NO_EVENT_DATA,
    ROLL_REASON_NO_EVENT_IN_RANGE,
    ROLL_REASON_NO_ROLL_DATA,
    ROLL_STATUS_APPLIED,
    ROLL_STATUS_NOT_APPLICABLE,
    ROLL_STATUS_UNAVAILABLE,
    build_roll_meta,
    interval_label_from_minutes,
)
from futures_trading.trading.application.strategy.backtest.runner import run_backtest
from futures_trading.trading.application.strategy.backtest.strategy_backtest import (
    MultiPeriodBacktestConfig,
    build_strategy_report,
)
from futures_trading.trading.domain.strategy_ir.validator import validate_ir
from tests.support.cost import legacy_cost_model

BASE = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)


def _bar(minutes: int, index: int, price: str = "3500") -> Bar:
    value = Decimal(price)
    return Bar(
        symbol="rb",
        interval_minutes=minutes,
        ts=BASE + timedelta(minutes=minutes * index),
        open=value,
        high=value + Decimal("2"),
        low=value - Decimal("2"),
        close=value,
        volume=Decimal("100"),
    )


def _ir_config(*, roll_mode: str = "auto") -> IrBacktestConfig:
    plan: dict[str, Any] = {
        "schema_version": 1,
        "source": "form_generated",
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "s1",
                "name": "规则 s1",
                "summary": "演示规则",
                "execution": {"timeframe": "1m", "mode": "next_open"},
            }
        ],
    }
    ir: dict[str, Any] = {
        "schema_version": 1,
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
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
    return IrBacktestConfig(
        run_id="report-meta-ir",
        plan=plan,
        ir=validate_ir(ir, plan=plan).normalized_ir,
        roll_mode=roll_mode,
    )


class TestIntervalLabel:
    def test_standard_tags_used_for_known_minutes(self) -> None:
        assert interval_label_from_minutes(1) == "1m"
        assert interval_label_from_minutes(60) == "60m"
        assert interval_label_from_minutes(240) == "4h"
        assert interval_label_from_minutes(1440) == "day"

    def test_unknown_minutes_is_not_empty(self) -> None:
        assert interval_label_from_minutes(120) == "120m"
        assert interval_label_from_minutes(0) == ""


class TestRollMeta:
    def test_three_states_are_distinguishable(self) -> None:
        missing = build_roll_meta(source_present=False, has_symbols=False)
        assert (missing.applicable, missing.status, missing.reason) == (
            False,
            ROLL_STATUS_UNAVAILABLE,
            ROLL_REASON_NO_ROLL_DATA,
        )

        no_symbol = build_roll_meta(source_present=True, has_symbols=False)
        assert (no_symbol.applicable, no_symbol.status, no_symbol.reason) == (
            False,
            ROLL_STATUS_NOT_APPLICABLE,
            ROLL_REASON_NO_EVENT_DATA,
        )

        empty_range = build_roll_meta(
            source_present=True, has_symbols=True, event_count=0
        )
        assert (empty_range.applicable, empty_range.status, empty_range.reason) == (
            True,
            ROLL_STATUS_APPLIED,
            ROLL_REASON_NO_EVENT_IN_RANGE,
        )

        applied = build_roll_meta(
            source_present=True,
            has_symbols=True,
            event_count=2,
            executed_count=1,
        )
        assert (applied.applicable, applied.status, applied.reason) == (
            True,
            ROLL_STATUS_APPLIED,
            "",
        )
        assert (applied.count, applied.executed_count) == (2, 1)

    def test_roll_disabled_is_explicit(self) -> None:
        meta = build_roll_meta(roll_mode="none", has_symbols=True, event_count=0)
        assert meta.applicable is False
        assert meta.status == ROLL_STATUS_NOT_APPLICABLE
        assert meta.reason == ROLL_REASON_DISABLED


class TestBuiltinReportMeta:
    def test_execution_interval_is_derived_from_interval_minutes(self) -> None:
        """config.interval 为空时仍按真实 bar 的 interval_minutes 推导（60m 不写 1h）。"""
        bars = [_bar(60, index, str(3500 + index)) for index in range(120)]
        config = BacktestConfig(
            universe=("rb",),
            params={"fast_window": 5, "slow_window": 20, "atr_window": 20},
            cost_model=legacy_cost_model(),
            interval="",
        )
        report = run_backtest(
            config,
            {"rb": bars},
            {"rb": get_instrument("rb")},
            run_id="report-meta-builtin",
        )
        cfg = report.to_dict()["config"]
        assert cfg["execution_interval"] == "60m"
        assert cfg["signal_intervals"] == ["60m"]
        assert cfg["execution_interval_applicable"] is True
        assert cfg["signal_intervals_applicable"] is True
        assert cfg["roll_applicable"] is False
        assert cfg["roll_status"] == ROLL_STATUS_NOT_APPLICABLE
        assert cfg["roll_reason"] == ROLL_REASON_NO_EVENT_DATA


class TestCodeReportMeta:
    def test_roll_meta_fields_are_complete(self) -> None:
        config = MultiPeriodBacktestConfig(
            strategy_name="demo",
            code_hash="abc",
            params={},
            signal_intervals=("15m",),
            execution_interval="1m",
            subscriptions=(("rb", "15m"),),
            roll_count=2,
            roll_events=({"symbol": "rb"}, {"symbol": "rb"}),
            roll_source_present=True,
            roll_has_symbols=True,
        )
        report = build_strategy_report(
            run_id="report-meta-code",
            config=config,
            result=BacktestResult(),
            initial_capital=Decimal("1000000"),
            risk_per_trade_pct=Decimal("0.01"),
        )
        cfg = report.to_dict()["config"]
        assert cfg["signal_intervals"] == ["15m"]
        assert cfg["execution_interval"] == "1m"
        assert cfg["signal_intervals_applicable"] is True
        assert cfg["execution_interval_applicable"] is True
        assert cfg["roll_count"] == 2
        assert cfg["roll_executed_count"] == 0
        assert cfg["roll_applicable"] is True
        assert cfg["roll_status"] == ROLL_STATUS_APPLIED
        assert cfg["roll_reason"] == ""

    def test_missing_roll_source_is_unavailable_not_zero(self) -> None:
        config = MultiPeriodBacktestConfig(
            strategy_name="demo",
            code_hash="abc",
            params={},
            signal_intervals=("15m",),
            execution_interval="1m",
            subscriptions=(("rb", "15m"),),
            roll_source_present=False,
            roll_has_symbols=False,
        )
        report = build_strategy_report(
            run_id="report-meta-code-missing",
            config=config,
            result=BacktestResult(),
            initial_capital=Decimal("1000000"),
            risk_per_trade_pct=Decimal("0.01"),
        )
        cfg = report.to_dict()["config"]
        assert cfg["roll_applicable"] is False
        assert cfg["roll_status"] == ROLL_STATUS_UNAVAILABLE
        assert cfg["roll_reason"] == ROLL_REASON_NO_ROLL_DATA


class TestIrReportMeta:
    def test_report_has_real_interval_and_roll_meta(self) -> None:
        result = IrBacktestResult(
            roll_event_count=2,
            roll_source_present=True,
            roll_has_symbols=True,
            roll_events=[{"status": "EXECUTED"}, {"status": "NO_POSITION"}],
        )
        report = build_ir_report(config=_ir_config(), result=result)
        cfg = report.to_dict()["config"]
        assert cfg["signal_intervals"] == ["15m"]
        assert cfg["execution_interval"] == "1m"
        assert cfg["signal_intervals_applicable"] is True
        assert cfg["execution_interval_applicable"] is True
        assert cfg["roll_count"] == 2
        assert cfg["roll_executed_count"] == 1
        assert cfg["roll_applicable"] is True
        assert cfg["roll_status"] == ROLL_STATUS_APPLIED

    def test_missing_roll_source_is_unavailable(self) -> None:
        result = IrBacktestResult(
            roll_event_count=0,
            roll_source_present=False,
            roll_has_symbols=False,
        )
        report = build_ir_report(config=_ir_config(), result=result)
        cfg = report.to_dict()["config"]
        assert cfg["roll_applicable"] is False
        assert cfg["roll_status"] == ROLL_STATUS_UNAVAILABLE
        assert cfg["roll_reason"] == ROLL_REASON_NO_ROLL_DATA

    def test_roll_mode_none_is_not_applicable(self) -> None:
        report = build_ir_report(
            config=_ir_config(roll_mode="none"),
            result=IrBacktestResult(roll_has_symbols=True),
        )
        cfg = report.to_dict()["config"]
        assert cfg["roll_applicable"] is False
        assert cfg["roll_status"] == ROLL_STATUS_NOT_APPLICABLE
        assert cfg["roll_reason"] == ROLL_REASON_DISABLED
