"""IR 回测任务接入：快照校验/数据覆盖/引擎分派（B8-B）。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from futures_trading.common.market_data_dto import Bar
from futures_trading.trading.application.strategy.backtest import backtest_service as backtest_service
from futures_trading.trading.application.strategy.backtest.backtest_service import BacktestJobSpec
from futures_trading.trading.domain.strategy_contract import StrategyContractViolation
from futures_trading.trading.domain.strategy_ir.validator import validate_ir
from futures_trading.trading.domain.strategy_plan.validator import validate_plan
from tests.support.cost import legacy_cost_model

BASE = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)


def _plan() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "source": "form_generated",
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "s1",
                "name": "示例",
                "summary": "示例规则",
                "execution": {"timeframe": "1m", "mode": "next_open"},
            }
        ],
    }


def _ir() -> dict[str, Any]:
    return {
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


def _spec(**overrides: Any) -> BacktestJobSpec:
    plan = _plan()
    ir = _ir()
    result = validate_ir(ir, plan=validate_plan(plan, mode="ir").normalized_plan)
    raw: dict[str, Any] = {
        "symbols": ["rb"],
        "interval": "15m",
        "strategy_kind": "IR",
        "plan": plan,
        "ir": ir,
        "plan_hash": validate_plan(plan, mode="ir").plan_hash,
        "compiled_hash": result.compiled_hash,
        "signal_intervals": ["15m"],
        "execution_interval": "1m",
        "initial_capital": "1000000",
    }
    raw.update(overrides)
    return BacktestJobSpec.from_dict(raw)


@pytest.fixture
def covered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        backtest_service,
        "available_data_symbols",
        lambda timeframes=None: {str(tf): {"rb"} for tf in (timeframes or ())},
    )


def test_ir_spec_passes_with_snapshot_hashes(covered: None) -> None:
    del covered
    _spec().validate()


def test_plan_hash_mismatch_rejected(covered: None) -> None:
    del covered
    with pytest.raises(StrategyContractViolation) as excinfo:
        _spec(plan_hash="0" * 64).validate()
    assert excinfo.value.code == "PLAN_HASH_MISMATCH"


def test_compiled_hash_mismatch_rejected(covered: None) -> None:
    del covered
    with pytest.raises(StrategyContractViolation) as excinfo:
        _spec(compiled_hash="0" * 64).validate()
    assert excinfo.value.code == "IR_SNAPSHOT_MISMATCH"


def test_missing_data_coverage_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        backtest_service,
        "available_data_symbols",
        lambda timeframes=None: {str(tf): set() for tf in (timeframes or ())},
    )
    with pytest.raises(StrategyContractViolation) as excinfo:
        _spec().validate()
    assert excinfo.value.code == "IR_DATA_COVERAGE_MISSING"
    assert excinfo.value.context["missing"]


def test_symbols_must_match_plan_universe(covered: None) -> None:
    del covered
    with pytest.raises(StrategyContractViolation) as excinfo:
        _spec(symbols=["rb", "i"]).validate()
    assert excinfo.value.code == "IR_INVALID"


def test_run_ir_job_builds_report(
    covered: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    del covered

    def _bar(symbol: str, minutes: int, ts: datetime, price: str) -> Bar:
        value = Decimal(price)
        return Bar(
            symbol=symbol,
            interval_minutes=minutes,
            ts=ts,
            open=value,
            high=value + Decimal("5"),
            low=value - Decimal("5"),
            close=value,
            volume=Decimal("100"),
            contract=f"{symbol}2510",
        )

    bars = {
        ("rb", "15m"): [_bar("rb", 15, BASE, "3500")],
        ("rb", "1m"): [
            _bar("rb", 1, BASE + timedelta(minutes=index), str(3500 + index))
            for index in range(30)
        ],
    }

    def _fake_load(
        symbol: str, interval: str, spec: BacktestJobSpec, *, data_label: str = "历史数据"
    ) -> list[Bar]:
        del spec, data_label
        return list(bars[(symbol, interval)])

    monkeypatch.setattr(backtest_service, "_load_range_bars", _fake_load)
    spec = _spec()
    spec.validate()
    report = backtest_service._run_ir_job(  # noqa: SLF001 - 定向验证 IR 分派
        "bt-ir-service",
        spec,
        cost_model=legacy_cost_model(),
        progress_callback=lambda _pct: None,
        cancel_check=lambda: False,
    )
    assert report.config["kind"] == "IR"
    assert report.config["plan_hash"] == spec.plan_hash
    assert report.config["compiled_hash"] == spec.compiled_hash
    assert report.config["lookahead_check"]["status"] == "PASS"
    # B-5：IR 未接入指标后复权 → 报告显式给出实际口径与未生效原因，
    # 不静默把请求的 ratio 当成已应用。
    assert report.config["roll_adjust"] == "none"
    assert report.config["roll_adjust_requested"] == "ratio"
    assert report.config["roll_adjust_applicable"] is False
    assert report.config["roll_adjust_reason"] == "IR_ROLL_ADJUST_UNSUPPORTED"
    assert report.timeline
    assert report.metrics["trade_count"] == 1


def test_run_ir_job_marks_none_request_applicable(
    covered: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B-5：请求 none 与 IR 实际口径一致，报告标记适用且无 unsupported 原因。"""
    del covered

    bars = {
        ("rb", "15m"): [
            Bar(
                symbol="rb",
                interval_minutes=15,
                ts=BASE,
                open=Decimal("3500"),
                high=Decimal("3505"),
                low=Decimal("3495"),
                close=Decimal("3500"),
                volume=Decimal("100"),
                contract="rb2510",
            )
        ],
        ("rb", "1m"): [
            Bar(
                symbol="rb",
                interval_minutes=1,
                ts=BASE + timedelta(minutes=index),
                open=Decimal(str(3500 + index)),
                high=Decimal(str(3500 + index)),
                low=Decimal(str(3500 + index)),
                close=Decimal(str(3500 + index)),
                volume=Decimal("100"),
                contract="rb2510",
            )
            for index in range(20)
        ],
    }

    monkeypatch.setattr(
        backtest_service,
        "_load_range_bars",
        lambda symbol, interval, _spec, **_kw: list(bars[(symbol, interval)]),
    )
    spec = _spec(roll_adjust="none")
    spec.validate()
    report = backtest_service._run_ir_job(  # noqa: SLF001 - 定向验证 IR 分派
        "bt-ir-roll-none",
        spec,
        cost_model=legacy_cost_model(),
        progress_callback=lambda _pct: None,
        cancel_check=lambda: False,
    )
    assert report.config["roll_adjust"] == "none"
    assert report.config["roll_adjust_requested"] == "none"
    assert report.config["roll_adjust_applicable"] is True
    assert report.config["roll_adjust_reason"] is None


def test_legacy_kind_rejected() -> None:
    with pytest.raises(StrategyContractViolation) as excinfo:
        _spec(strategy_kind="LEGACY").validate()
    assert excinfo.value.code == "LEGACY_BACKTEST_READONLY"
