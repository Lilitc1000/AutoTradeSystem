"""STRATEGY_PLAN v1 契约：正反例与入口一致性。"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from futures_trading.trading.domain.strategy_contract import StrategyContractViolation
from futures_trading.trading.domain.strategy_plan.validator import (
    required_data,
    validate_plan,
)


def _plan() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "source": "form_generated",
        "universe": {"mode": "symbols", "symbols": ["rb", "i"]},
        "timeframes": {"execution": "1m", "evaluation": ["3m", "15m", "60m"]},
        "rules": [
            {
                "id": "trend_pullback",
                "name": "趋势回踩",
                "summary": "1h 多头趋势下，15m 回踩 EMA20 后 3m 转强建仓",
                "execution": {"timeframe": "1m", "mode": "next_open"},
            }
        ],
    }


def _raises(plan: object, **kwargs: Any) -> StrategyContractViolation:
    with pytest.raises(StrategyContractViolation) as excinfo:
        validate_plan(plan, **kwargs)
    return excinfo.value


def test_valid_plan_normalizes_and_hashes_stably() -> None:
    first = validate_plan(_plan())
    second = validate_plan(copy.deepcopy(_plan()))
    assert first.plan_hash == second.plan_hash
    assert first.normalized_plan["universe"] == {"mode": "symbols", "symbols": ["rb", "i"]}
    assert first.warnings == []
    assert {"symbol": "rb", "timeframe": "60m"} in first.required_data
    assert {"symbol": "i", "timeframe": "1m"} in first.required_data
    assert len(first.required_data) == 2 * 4


def test_missing_schema_version_is_plan_invalid() -> None:
    plan = _plan()
    del plan["schema_version"]
    exc = _raises(plan)
    assert exc.code == "PLAN_INVALID"
    assert exc.path == "/schema_version"


def test_unknown_schema_version_is_unsupported() -> None:
    plan = _plan()
    plan["schema_version"] = 2
    exc = _raises(plan)
    assert exc.code == "PLAN_SCHEMA_VERSION_UNSUPPORTED"
    assert exc.path == "/schema_version"


def test_executable_fields_are_rejected_at_top_and_rule() -> None:
    plan = _plan()
    plan["conditions"] = {"op": "AND", "args": []}
    exc = _raises(plan)
    assert exc.code == "PLAN_INVALID"
    assert exc.path == "/conditions"

    plan = _plan()
    plan["rules"][0]["actions"] = [{"type": "OPEN", "direction": "LONG", "lots": 1}]
    exc = _raises(plan)
    assert exc.code == "PLAN_INVALID"
    assert exc.path == "/rules/0/actions"


@pytest.mark.parametrize(
    ("mutate", "expected_code"),
    [
        (lambda plan: plan["universe"].update(symbols=[]), "PLAN_UNIVERSE_INVALID"),
        (lambda plan: plan["universe"].update(symbols=["not-a-symbol"]), "PLAN_UNIVERSE_INVALID"),
        (lambda plan: plan["universe"].update(symbols=["JR"]), "PLAN_UNIVERSE_INVALID"),
        # INV-RU-01：非法 mode 属 universe policy 结构/枚举错误（新统一码）。
        (lambda plan: plan["universe"].update(mode="group"), "UNIVERSE_POLICY_INVALID"),
    ],
)
def test_universe_invalid(mutate: Any, expected_code: str) -> None:
    plan = _plan()
    mutate(plan)
    exc = _raises(plan)
    assert exc.code == expected_code
    assert exc.path is not None


def test_code_plan_allows_30m_execution_with_30m_evaluation() -> None:
    """CODE custom_code 可用 30m 执行（回测引擎已支持）；IR 仍受 15m 上限约束。"""
    plan = _plan()
    plan["timeframes"] = {"execution": "30m", "evaluation": ["30m", "day"]}
    for rule in plan["rules"]:
        rule["execution"]["timeframe"] = "30m"
    result = validate_plan(plan, mode="custom_code")
    assert result.normalized_plan["timeframes"]["execution"] == "30m"
    with pytest.raises(StrategyContractViolation) as exc_info:
        validate_plan(plan, mode="ir")
    assert exc_info.value.code == "PLAN_TIMEFRAME_INVALID"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda plan: plan["timeframes"].update(evaluation=[]),
        lambda plan: plan["timeframes"].update(evaluation=["2m"]),
        lambda plan: plan["timeframes"].update(execution="30m"),
        lambda plan: plan["timeframes"].update(execution="15m"),
    ],
)
def test_timeframes_invalid(mutate: Any) -> None:
    plan = _plan()
    mutate(plan)
    exc = _raises(plan)
    assert exc.code == "PLAN_TIMEFRAME_INVALID"


def test_duplicate_rule_id_is_rejected() -> None:
    plan = _plan()
    plan["rules"].append(copy.deepcopy(plan["rules"][0]))
    exc = _raises(plan)
    assert exc.code == "PLAN_DUPLICATE_RULE_ID"
    assert exc.path == "/rules/1/id"


@pytest.mark.parametrize("field", ["name", "summary"])
def test_rule_name_and_summary_required(field: str) -> None:
    plan = _plan()
    plan["rules"][0][field] = "   "
    exc = _raises(plan)
    assert exc.code == "PLAN_INVALID"
    assert exc.path == f"/rules/0/{field}"


def test_rule_id_pattern_enforced() -> None:
    plan = _plan()
    plan["rules"][0]["id"] = "Trend-Pullback"
    exc = _raises(plan)
    assert exc.code == "PLAN_INVALID"
    assert exc.path == "/rules/0/id"


def test_rule_execution_must_match_top_level() -> None:
    plan = _plan()
    plan["rules"][0]["execution"]["timeframe"] = "3m"
    exc = _raises(plan)
    assert exc.code == "PLAN_TIMEFRAME_INVALID"
    assert exc.path == "/rules/0/execution/timeframe"


def test_rule_mode_only_next_open() -> None:
    plan = _plan()
    plan["rules"][0]["execution"]["mode"] = "close"
    exc = _raises(plan)
    assert exc.code == "PLAN_INVALID"
    assert exc.path == "/rules/0/execution/mode"


def test_invalid_source_and_mode() -> None:
    plan = _plan()
    plan["source"] = "legacy"
    assert _raises(plan).code == "PLAN_INVALID"
    assert _raises(_plan(), mode="code").code == "PLAN_INVALID"


def test_source_mode_mismatch_only_warns() -> None:
    plan = _plan()
    plan["source"] = "custom_code"
    result = validate_plan(plan, mode="ir")
    assert [item["code"] for item in result.warnings] == ["PLAN_SOURCE_MODE_MISMATCH"]


def test_custom_code_entrypoints_must_match_rule_ids() -> None:
    plan = _plan()
    plan["source"] = "custom_code"
    result = validate_plan(plan, mode="custom_code", entrypoints={"trend_pullback": "Demo"})
    assert result.warnings == []

    exc = _raises(plan, mode="custom_code", entrypoints={"other": "Demo", "trend_pullback": "Demo"})
    assert exc.code == "PLAN_RULE_MISMATCH"
    assert exc.context == {"missing": [], "extra": ["other"]}

    warning_result = validate_plan(plan, mode="custom_code")
    assert [item["code"] for item in warning_result.warnings] == ["PLAN_ENTRYPOINTS_NOT_PROVIDED"]


def test_plan_schema_file_is_strict_contract_document() -> None:
    path = Path(__file__).resolve().parents[2] / "src/futures_trading/trading/domain/strategy_plan/schema_v1.json"
    schema = json.loads(path.read_text(encoding="utf-8"))
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {
        "schema_version",
        "source",
        "universe",
        "timeframes",
        "rules",
    }
    rule = schema["properties"]["rules"]["items"]
    assert rule["additionalProperties"] is False
    assert set(rule["required"]) == {"id", "name", "summary", "execution"}


def test_required_data_deduplicates_timeframes() -> None:
    result = validate_plan(_plan())
    assert result.required_data == required_data(result.normalized_plan)
