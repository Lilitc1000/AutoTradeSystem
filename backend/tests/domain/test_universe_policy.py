"""Batch A 验收 W-RU-01：auto universe policy 契约、IR 一致性与 static 回归。

覆盖设计 §2：
- auto 默认值显式物化、组规范化、边界 422 码、auto/static 严格互斥；
- ``policy_hash = sha256_hex(canon_json(normalized_universe))``；
- static 规范化与 plan_hash 逐位不变（硬编码改前基线）；
- IR universe 必须与 PLAN 规范化对象完全相等；auto 规则 symbols 动态/显式语义；
- ``required_data`` auto 返回空并带 dynamic 标记。
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from futures_trading.trading.application.strategy.live.strategy_ir_validate import (
    validate_ir_payload,
    validate_plan_payload,
)
from futures_trading.trading.domain.strategy_contract import (
    StrategyContractViolation,
    canon_json,
    sha256_hex,
)
from futures_trading.trading.domain.strategy_ir.validator import validate_ir
from futures_trading.trading.domain.strategy_plan.validator import (
    dynamic_required_data,
    required_data,
    validate_plan,
)
from futures_trading.trading.domain.universe import (
    AUTO_UNIVERSE_KEYS,
    DEFAULT_ELIGIBILITY_GROUPS,
    ELIGIBILITY_GROUP_ORDER,
    UniverseError,
    normalize_auto_universe,
    universe_policy_hash,
)

# 改前（HEAD 1d88b7c）static fixture 的规范化 plan_hash：改后必须逐位相等。
STATIC_PLAN_HASH = "3c060d3c178e120b4e68c424063438357cc7890b1f86dfeec4d14811850160aa"


def _ru_policy_static_plan() -> dict[str, Any]:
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


def _ru_policy_auto(**overrides: Any) -> dict[str, Any]:
    policy: dict[str, Any] = {"mode": "auto_turnover"}
    policy.update(overrides)
    return policy


def _ru_policy_auto_plan(*, policy: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "source": "form_generated",
        "universe": dict(policy or _ru_policy_auto()),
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


def _ru_policy_ir_for(universe: dict[str, Any], *, rule_symbols: Any = None) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "universe": copy.deepcopy(universe),
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "s1",
                "timeframes": ["15m"],
                "evaluate_on": ["15m"],
                "symbols": rule_symbols,
                "conditions": {
                    "op": "CMP",
                    "left": {"kind": "BAR_FIELD", "field": "close", "tf": "15m"},
                    "cmp": "GT",
                    "right": {"kind": "CONST", "value": "0"},
                },
                "actions": [{"type": "OPEN", "direction": "LONG", "lots": 1}],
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


def _ru_policy_raises(plan: object, **kwargs: Any) -> StrategyContractViolation:
    with pytest.raises(StrategyContractViolation) as excinfo:
        validate_plan(plan, **kwargs)
    return excinfo.value


# ---------------------------------------------------------------- static 回归
def test_static_plan_normalization_and_hash_are_byte_identical() -> None:
    result = validate_plan(_ru_policy_static_plan())
    expected_universe = {"mode": "symbols", "symbols": ["rb", "i"]}
    assert result.normalized_plan["universe"] == expected_universe
    assert canon_json(result.normalized_plan) == canon_json(
        {
            "schema_version": 1,
            "source": "form_generated",
            "universe": expected_universe,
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
    )
    assert result.plan_hash == STATIC_PLAN_HASH
    assert result.plan_hash == sha256_hex(result.normalized_plan)
    assert result.universe_policy is None
    assert result.dynamic_required_data is False
    assert result.policy_hash == sha256_hex(expected_universe)
    assert result.required_data and dynamic_required_data(result.normalized_plan) is False


def test_static_required_data_unchanged() -> None:
    result = validate_plan(_ru_policy_static_plan())
    assert {"symbol": "rb", "timeframe": "60m"} in result.required_data
    assert len(result.required_data) == 2 * 4
    assert result.required_data == required_data(result.normalized_plan)


# ---------------------------------------------------------------- auto 默认/规范化
def test_auto_defaults_are_materialized_and_hash_stable() -> None:
    first = validate_plan(_ru_policy_auto_plan())
    second = validate_plan(_ru_policy_auto_plan(policy={"mode": "auto_turnover", "evaluation": "after_close"}))
    expected = {
        "mode": "auto_turnover",
        "eligibility_groups": ["RETAIL"],
        "window_trading_days": 20,
        "min_avg_turnover_yuan": 2_000_000_000,
        "evaluation": "after_close",
        "effective": "next_trading_day_first_session",
        "removed_policy": "exit_only",
    }
    assert first.normalized_plan["universe"] == expected
    assert second.normalized_plan["universe"] == expected
    assert first.plan_hash == second.plan_hash
    assert first.policy_hash == universe_policy_hash(expected) == sha256_hex(expected)
    assert first.universe_policy == expected
    assert first.dynamic_required_data is True
    assert first.required_data == []
    assert set(expected) == AUTO_UNIVERSE_KEYS
    assert DEFAULT_ELIGIBILITY_GROUPS == ("RETAIL",)


def test_auto_groups_normalize_to_enum_order_and_dedupe() -> None:
    policy = _ru_policy_auto(
        eligibility_groups=["GATE_500K", "RETAIL", "GATE_100K", "RETAIL"],
        window_trading_days=1,
        min_avg_turnover_yuan=10**15,
    )
    normalized = normalize_auto_universe(policy)
    assert normalized["eligibility_groups"] == list(ELIGIBILITY_GROUP_ORDER)
    assert normalized["window_trading_days"] == 1
    assert normalized["min_avg_turnover_yuan"] == 10**15
    # 规范化后顺序唯一 → 同 policy 同 hash（与请求顺序无关）。
    reordered = _ru_policy_auto(
        eligibility_groups=["RETAIL", "GATE_500K", "GATE_100K"],
        window_trading_days=1,
        min_avg_turnover_yuan=10**15,
    )
    assert universe_policy_hash(normalize_auto_universe(reordered)) == universe_policy_hash(normalized)


def test_auto_policy_hash_changes_with_rule_fields() -> None:
    base = normalize_auto_universe(_ru_policy_auto())
    assert universe_policy_hash(base) != universe_policy_hash({**base, "window_trading_days": 21})
    assert universe_policy_hash(base) != universe_policy_hash({**base, "min_avg_turnover_yuan": 2_000_000_001})
    assert universe_policy_hash(base) != universe_policy_hash({**base, "eligibility_groups": ["GATE_100K"]})


# ---------------------------------------------------------------- 互斥/结构/边界 422
@pytest.mark.parametrize(
    ("universe", "expected_code", "expected_path"),
    [
        # 缺 mode / 非法 mode
        ({"symbols": ["rb"]}, "UNIVERSE_POLICY_INVALID", "/universe/mode"),
        ({"mode": "group", "symbols": ["rb"]}, "UNIVERSE_POLICY_INVALID", "/universe/mode"),
        # auto 禁 symbols
        ({"mode": "auto_turnover", "symbols": ["rb"]}, "UNIVERSE_POLICY_INVALID", "/universe/symbols"),
        # auto 未知字段
        ({"mode": "auto_turnover", "unexpected": 1}, "UNIVERSE_POLICY_INVALID", "/universe/unexpected"),
        # static 禁 auto 字段（逐字段覆盖）
        (
            {"mode": "symbols", "symbols": ["rb"], "eligibility_groups": ["RETAIL"]},
            "UNIVERSE_POLICY_INVALID",
            "/universe/eligibility_groups",
        ),
        (
            {"mode": "symbols", "symbols": ["rb"], "window_trading_days": 20},
            "UNIVERSE_POLICY_INVALID",
            "/universe/window_trading_days",
        ),
        (
            {"mode": "symbols", "symbols": ["rb"], "min_avg_turnover_yuan": 1},
            "UNIVERSE_POLICY_INVALID",
            "/universe/min_avg_turnover_yuan",
        ),
        (
            {"mode": "symbols", "symbols": ["rb"], "evaluation": "after_close"},
            "UNIVERSE_POLICY_INVALID",
            "/universe/evaluation",
        ),
        (
            {"mode": "symbols", "symbols": ["rb"], "effective": "next_trading_day_first_session"},
            "UNIVERSE_POLICY_INVALID",
            "/universe/effective",
        ),
        (
            {"mode": "symbols", "symbols": ["rb"], "removed_policy": "exit_only"},
            "UNIVERSE_POLICY_INVALID",
            "/universe/removed_policy",
        ),
        # static 未知字段
        ({"mode": "symbols", "symbols": ["rb"], "extra": 1}, "UNIVERSE_POLICY_INVALID", "/universe/extra"),
        # 组错误
        (
            {"mode": "auto_turnover", "eligibility_groups": []},
            "UNIVERSE_POLICY_INVALID",
            "/universe/eligibility_groups",
        ),
        (
            {"mode": "auto_turnover", "eligibility_groups": ["UNKNOWN"]},
            "UNIVERSE_GROUP_UNSUPPORTED",
            "/universe/eligibility_groups/0",
        ),
        (
            {"mode": "auto_turnover", "eligibility_groups": ["HIGH"]},
            "UNIVERSE_GROUP_UNSUPPORTED",
            "/universe/eligibility_groups/0",
        ),
        (
            {"mode": "auto_turnover", "eligibility_groups": [123]},
            "UNIVERSE_GROUP_UNSUPPORTED",
            "/universe/eligibility_groups/0",
        ),
        (
            {"mode": "auto_turnover", "eligibility_groups": "RETAIL"},
            "UNIVERSE_POLICY_INVALID",
            "/universe/eligibility_groups",
        ),
        # 窗口边界 / bool
        (
            {"mode": "auto_turnover", "window_trading_days": 0},
            "UNIVERSE_WINDOW_INVALID",
            "/universe/window_trading_days",
        ),
        (
            {"mode": "auto_turnover", "window_trading_days": 251},
            "UNIVERSE_WINDOW_INVALID",
            "/universe/window_trading_days",
        ),
        (
            {"mode": "auto_turnover", "window_trading_days": True},
            "UNIVERSE_WINDOW_INVALID",
            "/universe/window_trading_days",
        ),
        (
            {"mode": "auto_turnover", "window_trading_days": 20.0},
            "UNIVERSE_WINDOW_INVALID",
            "/universe/window_trading_days",
        ),
        # 金额边界 / bool
        (
            {"mode": "auto_turnover", "min_avg_turnover_yuan": 0},
            "UNIVERSE_THRESHOLD_INVALID",
            "/universe/min_avg_turnover_yuan",
        ),
        (
            {"mode": "auto_turnover", "min_avg_turnover_yuan": 10**15 + 1},
            "UNIVERSE_THRESHOLD_INVALID",
            "/universe/min_avg_turnover_yuan",
        ),
        (
            {"mode": "auto_turnover", "min_avg_turnover_yuan": True},
            "UNIVERSE_THRESHOLD_INVALID",
            "/universe/min_avg_turnover_yuan",
        ),
        (
            {"mode": "auto_turnover", "min_avg_turnover_yuan": 2_000_000_000.0},
            "UNIVERSE_THRESHOLD_INVALID",
            "/universe/min_avg_turnover_yuan",
        ),
        # 固定语义字段
        ({"mode": "auto_turnover", "evaluation": "intraday"}, "UNIVERSE_POLICY_INVALID", "/universe/evaluation"),
        ({"mode": "auto_turnover", "effective": "same_day"}, "UNIVERSE_POLICY_INVALID", "/universe/effective"),
        (
            {"mode": "auto_turnover", "removed_policy": "close_all"},
            "UNIVERSE_POLICY_INVALID",
            "/universe/removed_policy",
        ),
    ],
)
def test_universe_policy_validation_codes(universe: dict[str, Any], expected_code: str, expected_path: str) -> None:
    plan = _ru_policy_auto_plan() if universe.get("mode") == "auto_turnover" else _ru_policy_static_plan()
    plan["universe"] = universe
    exc = _ru_policy_raises(plan)
    assert exc.code == expected_code
    assert exc.path == expected_path
    assert exc.status_code == 422


def test_auto_policy_direct_normalizer_rejects_mixed_mode_for_preview() -> None:
    with pytest.raises(StrategyContractViolation) as excinfo:
        normalize_auto_universe({"mode": "symbols", "symbols": ["rb"]}, path="/policy")
    assert excinfo.value.code == "UNIVERSE_POLICY_INVALID"
    assert excinfo.value.path == "/policy/symbols"


# ---------------------------------------------------------------- IR 一致性 / 动态规则
def test_ir_auto_requires_exact_plan_universe_and_exposes_dynamic_fields() -> None:
    plan_result = validate_plan(_ru_policy_auto_plan())
    ir_result = validate_ir(
        _ru_policy_ir_for(plan_result.normalized_plan["universe"]),
        plan=plan_result.normalized_plan,
    )
    assert ir_result.normalized_ir["universe"] == plan_result.normalized_plan["universe"]
    assert ir_result.dynamic_required_data is True
    assert ir_result.required_data == []
    assert ir_result.universe_policy == plan_result.universe_policy
    assert ir_result.policy_hash == plan_result.policy_hash
    assert ir_result.normalized_ir["rules"][0]["symbols"] is None


@pytest.mark.parametrize(
    "mutate_ir_universe",
    [
        lambda u: u.update(window_trading_days=21),
        lambda u: u.update(min_avg_turnover_yuan=2_000_000_001),
        lambda u: u.update(eligibility_groups=["GATE_100K"]),
        lambda u: u.update(evaluation="intraday"),
    ],
)
def test_ir_auto_universe_mismatch_is_plan_rule_mismatch(mutate_ir_universe: Any) -> None:
    plan_result = validate_plan(_ru_policy_auto_plan())
    ir = _ru_policy_ir_for(plan_result.normalized_plan["universe"])
    mutate_ir_universe(ir["universe"])
    with pytest.raises(StrategyContractViolation) as excinfo:
        validate_ir(ir, plan=plan_result.normalized_plan)
    assert excinfo.value.code in {"PLAN_RULE_MISMATCH", "UNIVERSE_POLICY_INVALID"}
    if excinfo.value.code == "PLAN_RULE_MISMATCH":
        assert excinfo.value.path == "/universe"


def test_ir_auto_explicit_rule_symbols_any_registered_non_no_source() -> None:
    """未来成员可不在列表：显式规则可写任意已注册品种，只对当日 active 子集生效。"""
    plan_result = validate_plan(_ru_policy_auto_plan())
    ir = _ru_policy_ir_for(plan_result.normalized_plan["universe"], rule_symbols=["rb", "ag", "TA"])
    result = validate_ir(ir, plan=plan_result.normalized_plan)
    assert result.normalized_ir["rules"][0]["symbols"] == ["rb", "ag", "TA"]
    # 未注册/无行情源仍拒绝。
    for bad in (["not-a-symbol"], ["JR"]):
        ir_bad = _ru_policy_ir_for(plan_result.normalized_plan["universe"], rule_symbols=bad)
        with pytest.raises(StrategyContractViolation) as excinfo:
            validate_ir(ir_bad, plan=plan_result.normalized_plan)
        assert excinfo.value.code == "IR_REFERENCE_UNKNOWN"


def test_ir_static_rule_symbols_still_must_be_subset_of_universe() -> None:
    static_plan = _ru_policy_auto_plan()
    static_plan["universe"] = {"mode": "symbols", "symbols": ["rb", "i"]}
    plan_result = validate_plan(static_plan)
    # 静态 universe 只有 rb/i；显式 ag 仍必须 IR_REFERENCE_UNKNOWN（旧语义）。
    ir = _ru_policy_ir_for(plan_result.normalized_plan["universe"], rule_symbols=["rb", "ag"])
    with pytest.raises(StrategyContractViolation) as excinfo:
        validate_ir(ir, plan=plan_result.normalized_plan)
    assert excinfo.value.code == "IR_REFERENCE_UNKNOWN"


def test_validate_payloads_expose_auto_policy_fields_and_static_untouched() -> None:
    auto_payload = validate_plan_payload(_ru_policy_auto_plan(), mode="ir")
    assert auto_payload["dynamic_required_data"] is True
    assert auto_payload["required_data"] == []
    assert auto_payload["universe_policy"]["window_trading_days"] == 20
    assert auto_payload["policy_hash"] == universe_policy_hash(auto_payload["universe_policy"])

    plan_result = validate_plan(_ru_policy_auto_plan())
    ir_payload = validate_ir_payload(
        _ru_policy_auto_plan(),
        _ru_policy_ir_for(plan_result.normalized_plan["universe"]),
    )
    assert ir_payload["dynamic_required_data"] is True
    assert ir_payload["required_data"] == []
    assert ir_payload["universe_policy"] == plan_result.universe_policy
    assert ir_payload["policy_hash"] == plan_result.policy_hash

    static_payload = validate_plan_payload(_ru_policy_static_plan(), mode="ir")
    assert static_payload["universe_policy"] is None
    assert static_payload["dynamic_required_data"] is False
    assert static_payload["required_data"]


def test_schema_documents_auto_universe_and_strict_mutual_exclusion() -> None:
    """两份 schema_v1.json 必须声明 symbols|auto_turnover 二选一与 auto 7 键。"""
    import json

    root = Path(__file__).resolve().parents[2] / "src" / "futures_trading" / "trading" / "domain"
    for rel in ("strategy_plan/schema_v1.json", "strategy_ir/schema_v1.json"):
        schema = json.loads((root / rel).read_text(encoding="utf-8"))
        variants = schema["properties"]["universe"]["oneOf"]
        modes = sorted(v["properties"]["mode"]["const"] for v in variants)
        assert modes == ["auto_turnover", "symbols"]
        auto_variant = next(v for v in variants if v["properties"]["mode"]["const"] == "auto_turnover")
        assert set(auto_variant["properties"]) == AUTO_UNIVERSE_KEYS
        assert auto_variant["additionalProperties"] is False
        assert auto_variant["required"] == ["mode"]


def test_auto_policy_error_does_not_depend_on_universe_module_stub() -> None:
    """负向自检：UNKNOWN 不可选且空 groups 不得被当作默认 RETAIL 静默补齐。"""
    with pytest.raises(StrategyContractViolation) as excinfo:
        validate_plan(_ru_policy_auto_plan(policy=_ru_policy_auto(eligibility_groups=[])))
    assert excinfo.value.code == "UNIVERSE_POLICY_INVALID"
    # UniverseError 是独立的应用/路由错误类型；此用例只确认可导入与 detail 形状。
    err = UniverseError("UNIVERSE_DATA_NOT_READY", "未就绪", status_code=422, path="/as_of_trading_day")
    assert err.to_detail()["code"] == "UNIVERSE_DATA_NOT_READY"
    assert err.to_detail()["path"] == "/as_of_trading_day"
