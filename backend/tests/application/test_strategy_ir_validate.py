"""PLAN/IR validate/expand 用例与数据覆盖纯函数。"""

from __future__ import annotations

from typing import Any

import pytest

from futures_trading.trading.application.strategy.live.strategy_ir_validate import (
    available_data_symbols,
    check_data_coverage,
    expand_ir_payload,
    missing_data_coverage,
    required_strategy_data,
    validate_ir_payload,
    validate_plan_payload,
)
from futures_trading.trading.domain.strategy_contract import StrategyContractViolation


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
                "summary": "15m 收盘价大于 0",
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
                "actions": [{"type": "OPEN", "direction": "LONG", "lots": "risk"}],
                "execution": {"mode": "next_open"},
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


def test_validate_plan_payload_returns_normalized_contract() -> None:
    result = validate_plan_payload(_plan(), mode="ir")
    assert result["valid"] is True
    assert result["normalized_plan"]["rules"][0]["id"] == "s1"
    assert result["plan_hash"]
    assert result["required_data"] == [
        {"symbol": "rb", "timeframe": "15m"},
        {"symbol": "rb", "timeframe": "1m"},
    ]


def test_validate_ir_payload_is_deterministic() -> None:
    first = validate_ir_payload(_plan(), _ir())
    second = validate_ir_payload(_plan(), _ir())
    assert first["valid"] is True
    assert first["compiled_hash"] == second["compiled_hash"]
    assert first["plan_hash"] == second["plan_hash"]
    assert first["normalized_ir"]["schema_version"] == 1
    assert first["preset_ref"] is None


def test_validate_ir_payload_rejects_plan_mismatch() -> None:
    plan = _plan()
    plan["rules"][0]["id"] = "other"
    with pytest.raises(StrategyContractViolation) as excinfo:
        validate_ir_payload(plan, _ir())
    assert excinfo.value.code == "PLAN_RULE_MISMATCH"


@pytest.mark.parametrize(
    ("mutate_plan", "expected_path"),
    [
        (lambda plan: plan["universe"]["symbols"].append("i"), "/universe"),
        (
            lambda plan: plan["timeframes"]["evaluation"].append("60m"),
            "/timeframes/evaluation",
        ),
    ],
)
def test_plan_ir_mismatch_uses_single_error_code(mutate_plan: Any, expected_path: str) -> None:
    """PLAN↔IR 的 universe/timeframes 不一致统一 PLAN_RULE_MISMATCH。"""
    plan = _plan()
    mutate_plan(plan)
    with pytest.raises(StrategyContractViolation) as excinfo:
        validate_ir_payload(plan, _ir())
    assert excinfo.value.code == "PLAN_RULE_MISMATCH"
    assert excinfo.value.path == expected_path


def test_plan_ir_execution_mismatch_uses_same_error_code() -> None:
    """PLAN 1m / IR 3m 各自合法，但不一致仍统一 PLAN_RULE_MISMATCH。"""
    ir = _ir()
    ir["timeframes"]["execution"] = "3m"
    with pytest.raises(StrategyContractViolation) as excinfo:
        validate_ir_payload(_plan(), ir)
    assert excinfo.value.code == "PLAN_RULE_MISMATCH"
    assert excinfo.value.path == "/timeframes/execution"


@pytest.mark.parametrize(
    ("stage", "evaluation", "rule_id"),
    [
        ({"preset": "trend_pullback", "preset_version": 1}, ["3m", "15m", "60m"], "trend_pullback"),
        ({"preset": "breakout", "preset_version": 1}, ["15m", "60m"], "breakout"),
        ({"preset": "mean_reversion", "preset_version": 1}, ["3m", "15m"], "mean_reversion"),
    ],
)
def test_expand_ir_payload_expands_presets_without_writing(
    stage: dict[str, Any], evaluation: list[str], rule_id: str
) -> None:
    result = expand_ir_payload(
        stage=stage,
        universe={"mode": "symbols", "symbols": ["rb"]},
        timeframes={"execution": "1m", "evaluation": evaluation},
    )
    assert result["normalized_ir"]["rules"][0]["id"] == rule_id
    assert result["preset_ref"]["preset"] == stage["preset"]
    assert result["compiled_hash"]
    assert result["required_data"]


def test_trend_pullback_preset_maps_atr_period_into_stop() -> None:
    """预设 ``atr`` 周期必须落到 ATR stop，不能被吞掉/降级为默认值。"""
    result = expand_ir_payload(
        stage={
            "preset": "trend_pullback",
            "preset_version": 1,
            "params": {"atr": 21},
        },
        universe={"mode": "symbols", "symbols": ["rb"]},
        timeframes={"execution": "1m", "evaluation": ["3m", "15m", "60m"]},
    )
    rule = result["normalized_ir"]["rules"][0]
    open_action = rule["state_machine"]["states"]["ARMED"]["on"][1]["actions"][0]
    assert open_action["stop"]["period"] == 21
    assert open_action["stop"]["mult"] == 2
    assert open_action["take_profit"] == {"kind": "RR", "mult": 2}
    assert result["preset_ref"]["params"]["atr"] == 21


def test_trend_pullback_preset_default_atr_period_is_explicit() -> None:
    result = expand_ir_payload(
        stage={"preset": "trend_pullback", "preset_version": 1},
        universe={"mode": "symbols", "symbols": ["rb"]},
        timeframes={"execution": "1m", "evaluation": ["3m", "15m", "60m"]},
    )
    rule = result["normalized_ir"]["rules"][0]
    open_action = rule["state_machine"]["states"]["ARMED"]["on"][1]["actions"][0]
    assert open_action["stop"]["period"] == 14


def test_non_atr_stop_rejects_period() -> None:
    ir = _ir()
    ir["rules"][0]["actions"] = [
        {
            "type": "OPEN",
            "direction": "LONG",
            "lots": "risk",
            "stop": {"kind": "TICKS", "value": 10, "period": 14},
        }
    ]
    with pytest.raises(StrategyContractViolation) as excinfo:
        validate_ir_payload(_plan(), ir)
    assert excinfo.value.code == "IR_INVALID"
    assert excinfo.value.path == "/rules/0/actions/0/stop/period"


def test_missing_data_coverage_is_pure_and_case_insensitive() -> None:
    required = [
        {"symbol": "rb", "timeframe": "15m"},
        {"symbol": "i", "timeframe": "15m"},
        {"symbol": "rb", "timeframe": "3m"},
    ]
    assert missing_data_coverage(required, {"15m": {"RB"}, "3m": {"rb"}}) == [{"symbol": "i", "timeframe": "15m"}]


def test_check_data_coverage_uses_available_symbols(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "futures_trading.trading.application.strategy.live.strategy_ir_validate.available_data_symbols",
        lambda _timeframes=None: {"15m": {"rb"}, "1m": set()},
    )
    assert check_data_coverage(_plan()) == [{"symbol": "rb", "timeframe": "1m"}]


def test_available_data_symbols_returns_supported_keys() -> None:
    result = available_data_symbols()
    assert "1m" in result
    assert isinstance(result["1m"], set)


def test_required_strategy_data_uses_plan_union() -> None:
    plan = validate_plan_payload(_plan(), mode="ir")["normalized_plan"]
    assert required_strategy_data(plan) == [
        {"symbol": "rb", "timeframe": "15m"},
        {"symbol": "rb", "timeframe": "1m"},
    ]


def test_ir_close_optional_lots_is_normalized() -> None:
    """B-01 IR：CLOSE 可选 lots=正整数；省略仍全平。"""
    from futures_trading.trading.domain.strategy_ir.validator import validate_ir

    ir = _ir()
    ir["rules"][0]["actions"] = [{"type": "CLOSE", "scope": "rule", "lots": 2}]
    normalized = validate_ir(ir, plan=_plan()).normalized_ir
    action = normalized["rules"][0]["actions"][0]
    assert action == {"type": "CLOSE", "scope": "rule", "lots": 2}

    ir["rules"][0]["actions"] = [{"type": "CLOSE", "scope": "rule"}]
    normalized = validate_ir(ir, plan=_plan()).normalized_ir
    assert normalized["rules"][0]["actions"][0] == {"type": "CLOSE", "scope": "rule"}


@pytest.mark.parametrize("lots", [0, -1, "2", 1.5, True])
def test_ir_close_rejects_invalid_lots(lots: object) -> None:
    from futures_trading.trading.domain.strategy_ir.validator import validate_ir

    ir = _ir()
    ir["rules"][0]["actions"] = [{"type": "CLOSE", "scope": "rule", "lots": lots}]
    with pytest.raises(StrategyContractViolation) as excinfo:
        validate_ir(ir, plan=_plan())
    assert excinfo.value.code == "IR_INVALID"


def test_ir_cancel_does_not_accept_lots() -> None:
    from futures_trading.trading.domain.strategy_ir.validator import validate_ir

    ir = _ir()
    ir["rules"][0]["actions"] = [{"type": "CANCEL", "scope": "rule", "lots": 2}]
    with pytest.raises(StrategyContractViolation) as excinfo:
        validate_ir(ir, plan=_plan())
    assert excinfo.value.code == "IR_INVALID"
