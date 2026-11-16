"""B8-A：/api/strategies/plan/validate、ir/validate、ir/expand 路由契约。

路由本身只做鉴权/错误码映射；鉴权由 api_dashboard 的 include_router
（``Depends(get_current_user)``）统一挂载，测试直接调用处理函数验证错误体。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from futures_trading.trading.router import strategies

USER = SimpleNamespace(id=1, role="user", username="alice")
IR = {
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


def _detail(exc: HTTPException) -> dict[str, Any]:
    assert isinstance(exc.detail, dict)
    return exc.detail


async def test_plan_validate_returns_contract() -> None:
    payload = strategies.PlanValidateRequest(plan=_plan(), mode="ir")
    result = await strategies.validate_plan_endpoint(payload, USER)
    assert result["valid"] is True
    assert result["plan_hash"]
    assert result["normalized_plan"]["universe"]["symbols"] == ["rb"]


async def test_plan_validate_maps_422_with_pointer() -> None:
    bad = _plan()
    bad["rules"][0]["id"] = "Bad-ID"
    payload = strategies.PlanValidateRequest(plan=bad, mode="ir")
    with pytest.raises(HTTPException) as excinfo:
        await strategies.validate_plan_endpoint(payload, USER)
    exc = excinfo.value
    assert exc.status_code == 422
    detail = _detail(exc)
    assert detail["code"] == "PLAN_INVALID"
    assert detail["path"] == "/rules/0/id"


async def test_plan_validate_missing_plan_uses_plan_missing() -> None:
    payload = strategies.PlanValidateRequest(mode="ir")
    with pytest.raises(HTTPException) as excinfo:
        await strategies.validate_plan_endpoint(payload, USER)
    assert _detail(excinfo.value)["code"] == "PLAN_MISSING"


async def test_ir_validate_missing_ir_is_rejected() -> None:
    payload = strategies.IrValidateRequest(plan=_plan())
    with pytest.raises(HTTPException) as excinfo:
        await strategies.validate_ir_endpoint(payload, USER)
    assert _detail(excinfo.value)["code"] == "IR_INVALID"


async def test_plan_validate_custom_code_entrypoint_mismatch() -> None:
    plan = _plan()
    plan["source"] = "custom_code"
    payload = strategies.PlanValidateRequest(plan=plan, mode="custom_code", entrypoints=["other"])
    with pytest.raises(HTTPException) as excinfo:
        await strategies.validate_plan_endpoint(payload, USER)
    assert _detail(excinfo.value)["code"] == "PLAN_RULE_MISMATCH"


async def test_ir_validate_returns_compiled_hash() -> None:
    payload = strategies.IrValidateRequest(plan=_plan(), ir=IR)
    result = await strategies.validate_ir_endpoint(payload, USER)
    assert result["valid"] is True
    assert result["compiled_hash"]
    assert result["normalized_ir"]["rules"][0]["id"] == "s1"


async def test_ir_validate_maps_422_with_pointer() -> None:
    ir = {**IR, "schema_version": 2}
    payload = strategies.IrValidateRequest(plan=_plan(), ir=ir)
    with pytest.raises(HTTPException) as excinfo:
        await strategies.validate_ir_endpoint(payload, USER)
    exc = excinfo.value
    assert exc.status_code == 422
    assert _detail(exc)["code"] == "IR_SCHEMA_VERSION_UNSUPPORTED"
    assert _detail(exc)["path"] == "/schema_version"


async def test_ir_expand_returns_normalized_rules() -> None:
    payload = strategies.IrExpandRequest(
        stage={"preset": "trend_pullback", "preset_version": 1},
        universe={"mode": "symbols", "symbols": ["rb"]},
        timeframes={"execution": "1m", "evaluation": ["3m", "15m", "60m"]},
    )
    result = await strategies.expand_ir_endpoint(payload, USER)
    assert result["normalized_ir"]["rules"][0]["id"] == "trend_pullback"
    assert result["preset_ref"]["preset"] == "trend_pullback"


async def test_ir_expand_maps_preset_not_found() -> None:
    payload = strategies.IrExpandRequest(
        stage={"preset": "nope", "preset_version": 1},
        universe={"mode": "symbols", "symbols": ["rb"]},
        timeframes={"execution": "1m", "evaluation": ["15m"]},
    )
    with pytest.raises(HTTPException) as excinfo:
        await strategies.expand_ir_endpoint(payload, USER)
    assert _detail(excinfo.value)["code"] == "IR_PRESET_NOT_FOUND"
