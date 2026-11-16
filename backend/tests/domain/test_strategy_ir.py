"""Strategy IR v1 契约：条件树/状态机/动作/执行/参数/预设（B8-A）。"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from futures_trading.trading.domain.strategy_contract import StrategyContractViolation
from futures_trading.trading.domain.strategy_ir.presets import expand_stage
from futures_trading.trading.domain.strategy_ir.validator import validate_ir
from futures_trading.trading.domain.strategy_plan.validator import validate_plan


def _plan(universe: list[str] | None = None, evaluation: list[str] | None = None) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "source": "form_generated",
        "universe": {"mode": "symbols", "symbols": universe or ["rb"]},
        "timeframes": {
            "execution": "1m",
            "evaluation": evaluation or ["3m", "15m", "60m"],
        },
        "rules": [
            {
                "id": "trend_pullback",
                "name": "趋势回踩",
                "summary": "多周期趋势回踩",
                "execution": {"timeframe": "1m", "mode": "next_open"},
            }
        ],
    }


def _cmp(left: dict[str, Any], op: str, right: dict[str, Any]) -> dict[str, Any]:
    return {"op": "CMP", "left": left, "cmp": op, "right": right}


def _bar(field: str, tf: str) -> dict[str, Any]:
    return {"kind": "BAR_FIELD", "field": field, "tf": tf}


def _ema(period: int, tf: str) -> dict[str, Any]:
    return {"kind": "INDICATOR", "name": "ema", "params": {"period": period}, "tf": tf}


def _ir() -> dict[str, Any]:
    trend_ready = _cmp(_ema(20, "60m"), "GT", _ema(60, "60m"))
    pullback = _cmp(_bar("close", "3m"), "GT", _ema(20, "15m"))
    return {
        "schema_version": 1,
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "1m", "evaluation": ["3m", "15m", "60m"]},
        "rules": [
            {
                "id": "trend_pullback",
                "enabled": True,
                "symbols": None,
                "timeframes": ["3m", "15m", "60m"],
                "evaluate_on": ["3m"],
                "conditions": {"op": "AND", "args": [trend_ready, pullback]},
                "state_machine": {
                    "initial": "FLAT",
                    "states": {
                        "FLAT": {"on": [{"to": "ARMED", "when": pullback}]},
                        "ARMED": {
                            "on": [
                                {
                                    "to": "IN_POSITION",
                                    "when": _cmp(_bar("close", "3m"), "CROSS_OVER", _ema(20, "15m")),
                                    "actions": [
                                        {
                                            "type": "OPEN",
                                            "direction": "LONG",
                                            "lots": "risk",
                                            "stop": {"kind": "ATR", "mult": 2, "tf": "15m"},
                                        }
                                    ],
                                }
                            ]
                        },
                        "IN_POSITION": {
                            "on": [
                                {
                                    "to": "FLAT",
                                    "when": _cmp(
                                        {"kind": "POSITION", "field": "quantity", "symbol": "self"},
                                        "LTE",
                                        {"kind": "CONST", "value": "0"},
                                    ),
                                }
                            ]
                        },
                    },
                },
                "actions": [{"type": "CLOSE", "scope": "rule"}],
                "execution": {"mode": "next_open", "max_slippage_ticks": 2},
                "cooldown": {"after_open_bars": 1, "after_close_bars": 1, "scope": "entry"},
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


def _raises(ir: object, **kwargs: Any) -> StrategyContractViolation:
    with pytest.raises(StrategyContractViolation) as excinfo:
        validate_ir(ir, **kwargs)
    return excinfo.value


def _normalized_plan(**kwargs: Any) -> dict[str, Any]:
    return validate_plan(_plan(**kwargs)).normalized_plan


def test_valid_ir_compiles_and_hashes_stably() -> None:
    plan = _normalized_plan()
    first = validate_ir(_ir(), plan=plan)
    second = validate_ir(copy.deepcopy(_ir()), plan=copy.deepcopy(plan))
    assert first.compiled_hash == second.compiled_hash
    assert first.plan_hash is not None
    assert first.normalized_ir["rules"][0]["timeframes"] == ["3m", "15m", "60m"]
    assert first.normalized_ir["rules"][0]["execution"] == {
        "mode": "next_open",
        "max_slippage_ticks": 2,
    }
    assert first.preset_ref is None
    assert {"symbol": "rb", "timeframe": "60m"} in first.required_data


def test_missing_and_unknown_schema_version() -> None:
    ir = _ir()
    del ir["schema_version"]
    exc = _raises(ir)
    assert exc.code == "IR_INVALID"
    assert exc.path == "/schema_version"

    ir = _ir()
    ir["schema_version"] = 2
    exc = _raises(ir)
    assert exc.code == "IR_SCHEMA_VERSION_UNSUPPORTED"


def test_ir_cannot_embed_code_or_entrypoints() -> None:
    ir = _ir()
    ir["code"] = "class X: pass"
    exc = _raises(ir)
    assert exc.code == "IR_INVALID"
    assert exc.path == "/code"

    ir = _ir()
    ir["rules"][0]["entrypoints"] = {"a": "b"}
    exc = _raises(ir)
    assert exc.code == "IR_INVALID"
    assert exc.path == "/rules/0/entrypoints"


def test_or_and_not_conditions_accepted() -> None:
    ir = _ir()
    roe = _cmp(_bar("close", "3m"), "GT", _ema(20, "15m"))
    trend = _cmp(_ema(20, "60m"), "GT", _ema(60, "60m"))
    ir["rules"][0]["conditions"] = {
        "op": "OR",
        "args": [trend, {"op": "NOT", "arg": roe}],
    }
    result = validate_ir(ir)
    assert result.normalized_ir["rules"][0]["conditions"]["op"] == "OR"


def test_condition_depth_limit_is_enforced() -> None:
    ir = _ir()
    node: dict[str, Any] = _cmp(_bar("close", "3m"), "GT", _ema(20, "15m"))
    for _ in range(9):
        node = {"op": "NOT", "arg": node}
    ir["rules"][0]["conditions"] = node
    exc = _raises(ir)
    assert exc.code == "IR_CONDITION_LIMIT_EXCEEDED"
    assert exc.path is not None


def test_condition_node_limit_is_enforced() -> None:
    ir = _ir()
    leaf = _cmp(_bar("close", "3m"), "GT", _ema(20, "15m"))
    ir["rules"][0]["conditions"] = {"op": "AND", "args": [copy.deepcopy(leaf) for _ in range(200)]}
    exc = _raises(ir)
    assert exc.code == "IR_CONDITION_LIMIT_EXCEEDED"


def test_condition_op_whitelist_rejects_expressions() -> None:
    ir = _ir()
    ir["rules"][0]["conditions"] = {"op": "PYTHON", "args": []}
    exc = _raises(ir)
    assert exc.code == "IR_INVALID"
    assert exc.path == "/rules/0/conditions/op"


def test_condition_leaf_requires_tf() -> None:
    ir = _ir()
    ir["rules"][0]["conditions"] = _cmp(
        {"kind": "BAR_FIELD", "field": "close"}, "GT", {"kind": "CONST", "value": "0"}
    )
    exc = _raises(ir)
    assert exc.code == "IR_INVALID"
    assert exc.path == "/rules/0/conditions/left/tf"


def test_condition_tf_must_be_declared_and_supported() -> None:
    ir = _ir()
    ir["rules"][0]["conditions"] = _cmp(_bar("close", "30m"), "GT", _ema(20, "15m"))
    exc = _raises(ir)
    assert exc.code == "IR_REFERENCE_UNKNOWN"
    assert exc.path == "/rules/0/conditions/left/tf"

    ir = _ir()
    ir["rules"][0]["conditions"] = _cmp(_bar("close", "2m"), "GT", _ema(20, "15m"))
    exc = _raises(ir)
    assert exc.code == "IR_TIMEFRAME_UNSUPPORTED"


def test_evaluate_on_must_be_subset_of_rule_timeframes() -> None:
    ir = _ir()
    ir["rules"][0]["evaluate_on"] = ["5m"]
    exc = _raises(ir)
    assert exc.code == "IR_REFERENCE_UNKNOWN"
    assert exc.path == "/rules/0/evaluate_on/0"


def test_rule_timeframes_must_equal_referenced_union() -> None:
    ir = _ir()
    ir["timeframes"]["evaluation"].append("30m")
    ir["rules"][0]["timeframes"].append("30m")
    exc = _raises(ir)
    assert exc.code == "IR_INVALID"
    assert exc.path == "/rules/0/timeframes"
    assert exc.context["missing"] == ["30m"]


def test_unknown_indicator_is_reference_unknown() -> None:
    ir = _ir()
    ir["rules"][0]["conditions"] = _cmp(
        {"kind": "INDICATOR", "name": "magic", "params": {"period": 2}, "tf": "15m"},
        "GT",
        _ema(20, "15m"),
    )
    exc = _raises(ir)
    assert exc.code == "IR_REFERENCE_UNKNOWN"
    assert exc.path == "/rules/0/conditions/left/name"


def test_indicator_params_whitelist() -> None:
    ir = _ir()
    ir["rules"][0]["conditions"] = _cmp(
        {"kind": "INDICATOR", "name": "ema", "params": {"period": 1}, "tf": "15m"},
        "GT",
        _ema(20, "15m"),
    )
    exc = _raises(ir)
    assert exc.code == "IR_PARAM_INVALID"


def test_volume_ratio_operand_is_supported() -> None:
    ir = _ir()
    ir["rules"][0]["conditions"] = {
        "op": "AND",
        "args": [
            _cmp(_ema(20, "60m"), "GT", _ema(60, "60m")),
            _cmp(
                {"kind": "VOLUME_RATIO", "tf": "15m", "period": 20},
                "GT",
                {"kind": "CONST", "value": "1.5"},
            ),
        ],
    }
    result = validate_ir(ir)
    assert result.normalized_ir["rules"][0]["conditions"]["args"][1]["left"]["kind"] == "VOLUME_RATIO"


def test_execution_timeframe_errors_use_ir_codes() -> None:
    ir = _ir()
    ir["timeframes"]["execution"] = "60m"
    exc = _raises(ir)
    assert exc.code == "IR_EXECUTION_TIMEFRAME_INVALID"


def test_ttl_fields_are_rejected() -> None:
    ir = _ir()
    ir["rules"][0]["execution"]["ttl_bars"] = 1
    exc = _raises(ir)
    assert exc.code == "IR_INVALID"
    assert exc.path == "/rules/0/execution/ttl_bars"


def test_policy_true_is_unsupported() -> None:
    ir = _ir()
    ir["position_policy"]["stack"] = True
    exc = _raises(ir)
    assert exc.code == "IR_POLICY_UNSUPPORTED"
    assert exc.path == "/position_policy/stack"


def test_state_machine_unknown_target() -> None:
    ir = _ir()
    ir["rules"][0]["state_machine"]["states"]["FLAT"]["on"][0]["to"] = "MISSING"
    exc = _raises(ir)
    assert exc.code == "IR_REFERENCE_UNKNOWN"
    assert exc.path == "/rules/0/state_machine/states/FLAT/on/0/to"


def test_state_machine_initial_must_be_flat() -> None:
    ir = _ir()
    ir["rules"][0]["state_machine"]["initial"] = "ARMED"
    exc = _raises(ir)
    assert exc.code == "IR_INVALID"
    assert exc.path == "/rules/0/state_machine/initial"


def test_state_machine_rejects_idle_state() -> None:
    """IDLE 不进入状态机：空仓唯一表示为 FLAT。"""
    ir = _ir()
    ir["rules"][0]["state_machine"]["states"]["IDLE"] = {"on": []}
    exc = _raises(ir)
    assert exc.code == "IR_INVALID"
    assert exc.path == "/rules/0/state_machine/states/IDLE"


def test_state_machine_requires_exit_to_flat() -> None:
    ir = _ir()
    ir["rules"][0]["state_machine"]["states"]["IN_POSITION"]["on"] = []
    exc = _raises(ir)
    assert exc.code == "IR_INVALID"
    assert exc.path == "/rules/0/state_machine/states"


def test_actions_require_at_least_one_and_single_trade_action() -> None:
    ir = _ir()
    ir["rules"][0]["actions"] = []
    ir["rules"][0]["state_machine"]["states"]["ARMED"]["on"][0].pop("actions")
    exc = _raises(ir)
    assert exc.code == "IR_INVALID"
    assert exc.path == "/rules/0/actions"

    ir = _ir()
    ir["rules"][0]["actions"] = [
        {"type": "OPEN", "direction": "LONG", "lots": 1},
        {"type": "CLOSE", "scope": "rule"},
    ]
    exc = _raises(ir)
    assert exc.code == "IR_INVALID"
    assert exc.path == "/rules/0/actions"


def _set_open_action(ir: dict[str, Any], action: dict[str, Any]) -> None:
    ir["rules"][0]["state_machine"]["states"]["ARMED"]["on"][0]["actions"] = [action]


@pytest.mark.parametrize("legacy", [3600, "3600"])
def test_take_profit_absolute_price_is_rejected(legacy: object) -> None:
    """B8-B：take_profit 与 stop 同结构，旧裸绝对价格明确 422、不兼容。"""
    ir = _ir()
    _set_open_action(
        ir,
        {"type": "OPEN", "direction": "LONG", "lots": 1, "take_profit": legacy},
    )
    exc = _raises(ir)
    assert exc.code == "IR_INVALID"
    assert exc.path == "/rules/0/state_machine/states/ARMED/on/0/actions/0/take_profit"
    assert "绝对价格" in exc.message


def test_rr_take_profit_requires_stop() -> None:
    ir = _ir()
    _set_open_action(
        ir,
        {
            "type": "OPEN",
            "direction": "LONG",
            "lots": 1,
            "take_profit": {"kind": "RR", "mult": 2},
        },
    )
    exc = _raises(ir)
    assert exc.code == "IR_INVALID"
    assert exc.path == "/rules/0/state_machine/states/ARMED/on/0/actions/0/take_profit"
    assert "stop" in exc.message


@pytest.mark.parametrize(
    ("extra", "path_suffix"),
    [
        ({"value": 2}, "/value"),
        ({"period": 14}, "/period"),
        ({"tf": "15m"}, "/tf"),
    ],
)
def test_rr_take_profit_rejects_non_ratio_fields(extra: dict[str, Any], path_suffix: str) -> None:
    ir = _ir()
    _set_open_action(
        ir,
        {
            "type": "OPEN",
            "direction": "LONG",
            "lots": 1,
            "stop": {"kind": "ATR", "mult": 2, "tf": "15m"},
            "take_profit": {"kind": "RR", "mult": 2, **extra},
        },
    )
    exc = _raises(ir)
    assert exc.code == "IR_INVALID"
    assert exc.path and exc.path.endswith("/take_profit" + path_suffix)


def test_take_profit_atr_tf_must_be_declared() -> None:
    ir = _ir()
    _set_open_action(
        ir,
        {
            "type": "OPEN",
            "direction": "LONG",
            "lots": 1,
            "take_profit": {"kind": "ATR", "mult": 3, "tf": "30m"},
        },
    )
    exc = _raises(ir)
    assert exc.code == "IR_REFERENCE_UNKNOWN"
    assert exc.path and exc.path.endswith("/take_profit/tf")


def test_take_profit_rr_is_normalized_with_stop() -> None:
    ir = _ir()
    _set_open_action(
        ir,
        {
            "type": "OPEN",
            "direction": "LONG",
            "lots": 1,
            "stop": {"kind": "ATR", "mult": 2, "tf": "15m"},
            "take_profit": {"kind": "RR", "mult": 2},
        },
    )
    action = validate_ir(ir).normalized_ir["rules"][0]["state_machine"]["states"]["ARMED"][
        "on"
    ][0]["actions"][0]
    assert action["take_profit"] == {"kind": "RR", "mult": 2}
    assert action["stop"]["kind"] == "ATR"


def test_params_resolution_order_and_validation() -> None:
    ir = _ir()
    ir["params_schema"] = {"fast": {"label": "快线", "type": "int", "default": 20, "min": 2}}
    ir["params"] = {"fast": 10}
    ir["rules"][0]["params"] = {"fast": 5}
    ir["rules"][0]["conditions"] = {
        "op": "AND",
        "args": [
            _cmp(_ema(20, "60m"), "GT", _ema(60, "60m")),
            _cmp({"kind": "PARAM", "name": "fast"}, "GT", {"kind": "CONST", "value": "2"}),
        ],
    }
    result = validate_ir(ir)
    assert result.normalized_ir["rules"][0]["params"] == {"fast": 5}
    assert result.warnings == []

    ir = _ir()
    ir["params_schema"] = {"fast": {"label": "快线", "type": "int", "min": 2}}
    ir["rules"][0]["conditions"] = {
        "op": "AND",
        "args": [
            _cmp(_ema(20, "60m"), "GT", _ema(60, "60m")),
            _cmp({"kind": "PARAM", "name": "fast"}, "GT", {"kind": "CONST", "value": "2"}),
        ],
    }
    exc = _raises(ir)
    assert exc.code == "IR_PARAM_INVALID"
    assert "缺少值" in exc.message


def test_unknown_or_invalid_params_are_rejected() -> None:
    ir = _ir()
    ir["params_schema"] = {"fast": {"label": "快线", "type": "int", "default": 20, "min": 2}}
    ir["params"] = {"slow": 3}
    assert _raises(ir).code == "IR_PARAM_INVALID"

    ir = _ir()
    ir["params_schema"] = {"fast": {"label": "快线", "type": "int", "default": 20, "min": 2}}
    ir["params"] = {"fast": "x"}
    assert _raises(ir).code == "IR_PARAM_INVALID"

    ir = _ir()
    ir["params_schema"] = {"fast": {"label": "快线", "type": "int", "default": 20, "min": 2}}
    ir["params"] = {"fast": 1}
    assert _raises(ir).code == "IR_PARAM_INVALID"

    ir = _ir()
    ir["params_schema"] = {
        "mode": {"label": "模式", "type": "enum", "default": "a", "options": ["a", "b"]}
    }
    ir["params"] = {"mode": "c"}
    assert _raises(ir).code == "IR_PARAM_INVALID"


def test_unused_param_only_warns() -> None:
    ir = _ir()
    ir["params_schema"] = {"fast": {"label": "快线", "type": "int", "default": 20}}
    result = validate_ir(ir)
    assert [item["code"] for item in result.warnings] == ["IR_PARAM_UNUSED"]


def test_plan_consistency_checks() -> None:
    ir = _ir()
    plan = _normalized_plan()
    plan["rules"][0]["id"] = "other"
    exc = _raises(ir, plan=plan)
    assert exc.code == "PLAN_RULE_MISMATCH"

    # INV-PLAN-05：rule id/universe/timeframes/execution 任一不一致统一
    # PLAN_RULE_MISMATCH，避免调用方误以为只是 IR 本体问题。
    ir = _ir()
    plan = _normalized_plan(universe=["rb", "i"])
    exc = _raises(ir, plan=plan)
    assert exc.code == "PLAN_RULE_MISMATCH"
    assert exc.path == "/universe"

    ir = _ir()
    plan = _normalized_plan(evaluation=["3m", "15m"])
    exc = _raises(ir, plan=plan)
    assert exc.code == "PLAN_RULE_MISMATCH"
    assert exc.path == "/timeframes/evaluation"


def _stage_ir(stage: dict[str, Any], evaluation: list[str]) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "1m", "evaluation": evaluation},
        "stage": stage,
        "position_policy": {
            "ownership": "open_rule",
            "reverse": False,
            "stack": False,
            "adopt_external": False,
            "max_open_per_symbol": 1,
        },
    }


def test_preset_expansion_is_deterministic() -> None:
    stage = {"preset": "trend_pullback", "preset_version": 1, "params": {}}
    ir = _stage_ir(stage, ["3m", "15m", "60m"])
    first = validate_ir(ir)
    second = validate_ir(copy.deepcopy(ir))
    assert first.compiled_hash == second.compiled_hash
    assert first.preset_ref is not None
    assert first.preset_ref["preset"] == "trend_pullback"
    rule = first.normalized_ir["rules"][0]
    assert rule["id"] == "trend_pullback"
    assert "state_machine" in rule
    assert rule["execution"]["mode"] == "next_open"

    rules, preset_ref = expand_stage(stage, evaluation_timeframes=["3m", "15m", "60m"])
    assert rules[0]["id"] == "trend_pullback"
    assert preset_ref["version"] == 1


@pytest.mark.parametrize(
    ("stage", "evaluation", "code"),
    [
        ({"preset": "unknown", "preset_version": 1}, ["3m"], "IR_PRESET_NOT_FOUND"),
        (
            {"preset": "trend_pullback", "preset_version": 2},
            ["3m", "15m", "60m"],
            "IR_PRESET_NOT_FOUND",
        ),
        (
            {"preset": "trend_pullback", "preset_version": 1, "params": {"fast": 60}},
            ["3m", "15m", "60m"],
            "IR_PARAM_INVALID",
        ),
        (
            {"preset": "trend_pullback", "preset_version": 1, "params": {"entry_tf": "1m"}},
            ["3m", "15m", "60m"],
            "IR_REFERENCE_UNKNOWN",
        ),
    ],
)
def test_preset_errors(stage: dict[str, Any], evaluation: list[str], code: str) -> None:
    exc = _raises(_stage_ir(stage, evaluation))
    assert exc.code == code


def test_ir_schema_file_is_strict_contract_document() -> None:
    path = (
        Path(__file__).resolve().parents[2]
        / "src/futures_trading/trading/domain/strategy_ir/schema_v1.json"
    )
    schema = json.loads(path.read_text(encoding="utf-8"))
    assert schema["additionalProperties"] is False
    assert {"schema_version", "universe", "timeframes", "rules", "position_policy"} <= set(
        schema["required"]
    )
    assert "condition" in schema["$defs"]
    execution = schema["$defs"]["rule"]["properties"]["execution"]
    assert execution["additionalProperties"] is False
    assert execution["properties"]["mode"] == {"const": "next_open"}


def test_breakout_and_mean_reversion_expand() -> None:
    breakout = validate_ir(_stage_ir({"preset": "breakout", "preset_version": 1}, ["15m", "60m"]))
    assert breakout.normalized_ir["rules"][0]["id"] == "breakout"

    mean = validate_ir(_stage_ir({"preset": "mean_reversion", "preset_version": 1}, ["3m", "15m"]))
    assert mean.normalized_ir["rules"][0]["id"] == "mean_reversion"
