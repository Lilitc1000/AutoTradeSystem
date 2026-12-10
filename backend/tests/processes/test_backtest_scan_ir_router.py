"""IR 参数扫描路由：PLAN 快照一致性、int-only 与遮蔽预检。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from futures_trading.trading.application import strategy as strategy_service
from futures_trading.trading.domain.strategy_ir.validator import validate_ir
from futures_trading.trading.domain.strategy_plan.validator import validate_plan
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import backtest
from tests.support.cost import legacy_cost_model
from tests.support.strategy_db import code_contract_kwargs, patch_strategy_service_db

pytestmark = pytest.mark.asyncio

CODE = """
from futures_trading.strategy_sdk import Strategy

class Demo(Strategy):
    pass
"""

IR_PARAMS_SCHEMA = {
    "lookback": {
        "type": "int",
        "label": "回看窗口",
        "default": 10,
        "min": 2,
        "max": 50,
    },
}


def _ir_user(user_id: int) -> SimpleNamespace:
    return SimpleNamespace(id=user_id, username=f"ir{user_id}", role="admin", live_enabled=False)


def _wire_ir_scan(monkeypatch: pytest.MonkeyPatch, db: Database) -> None:
    monkeypatch.setattr(backtest, "database", db)
    patch_strategy_service_db(monkeypatch, db)


def _ir_scan_request(**overrides: Any) -> backtest.ScanRequest:
    payload: dict[str, Any] = {
        "symbols": ["rb"],
        "signal_intervals": ["15m"],
        "execution_interval": "1m",
        "grid": {"lookback": [5, 10]},
    }
    payload.update(overrides)
    return backtest.ScanRequest(**payload)


def _plan() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "source": "form_generated",
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "demo",
                "name": "示例",
                "summary": "示例规则",
                "execution": {"timeframe": "1m", "mode": "next_open"},
            }
        ],
    }


def _ir_snapshot_payload(
    *, schema: dict[str, Any] | None = None, params: dict[str, Any] | None = None
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "demo",
                "enabled": True,
                "symbols": None,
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
        "params_schema": dict(schema if schema is not None else IR_PARAMS_SCHEMA),
        "params": dict(params if params is not None else {"lookback": 10}),
    }


def _fake_submit(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    async def _cost(_raw: dict[str, Any]):
        return legacy_cost_model()

    async def _submit(raw: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
        captured["raw"] = raw
        captured["snapshot"] = snapshot
        return {
            "strategy_id": raw.get("strategy_id"),
            "strategy_version": raw.get("strategy_version"),
            "signal_intervals": raw.get("signal_intervals"),
            "execution_interval": raw.get("execution_interval"),
            "grid": {},
            "candidate_count": 1,
            "evaluated_count": 1,
            "partial": False,
            "results": [],
            "failures": [],
        }

    monkeypatch.setattr(backtest, "build_job_cost_model", _cost)
    monkeypatch.setattr(backtest, "submit_scan", _submit)
    return captured


async def _seed_ir_strategy(
    db: Database,
    *,
    plan: dict[str, Any] | None = None,
    ir_snapshot: dict[str, Any] | None = None,
) -> tuple[SimpleNamespace, str]:
    async with db.session() as session:
        user = models.WebUser(username="ir-scan", password_hash="x", role="admin")
        session.add(user)
        await session.flush()
        user_id = int(user.id)
    strategy = await strategy_service.create_strategy(
        name="ir-scan",
        **code_contract_kwargs(CODE),
        params_schema=IR_PARAMS_SCHEMA,
        owner_id=user_id,
        is_admin=True,
    )
    plan_result = validate_plan(plan or _plan(), mode="ir")
    ir_result = validate_ir(
        ir_snapshot or _ir_snapshot_payload(), plan=plan_result.normalized_plan
    )
    async with db.session() as session:
        version = (
            await session.execute(
                select(models.StrategyVersion).where(
                    models.StrategyVersion.strategy_pk == strategy["id"]
                )
            )
        ).scalar_one()
        version.kind = "IR"
        version.plan = plan_result.normalized_plan
        version.plan_schema_version = 1
        version.plan_hash = plan_result.plan_hash
        version.ir = ir_result.normalized_ir
        version.ir_schema_version = 1
        version.compiled_hash = ir_result.compiled_hash
        version.params = dict(ir_result.normalized_ir.get("params") or {})
        version.params_schema = dict(ir_result.normalized_ir.get("params_schema") or {})
    return _ir_user(user_id), str(strategy["strategy_id"])


async def test_ir_scan_dispatches_plan_snapshot(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wire_ir_scan(monkeypatch, db)
    captured = _fake_submit(monkeypatch)
    user, strategy_id = await _seed_ir_strategy(db)
    result = await backtest.create_scan(_ir_scan_request(strategy_id=strategy_id), user)

    raw = captured["raw"]
    assert raw["strategy_kind"] == "IR"
    assert raw["plan"]["universe"]["symbols"] == ["rb"]
    assert raw["ir"]["params"] == {"lookback": 10}
    assert raw["base_params"] == {"lookback": 10}
    assert raw["roll_adjust"] == "none"
    assert result["strategy_id"] == strategy_id


@pytest.mark.parametrize(
    ("field", "override"),
    [
        ("symbols", {"symbols": ["hc"]}),
        ("signal_intervals", {"signal_intervals": ["3m"]}),
        ("execution_interval", {"execution_interval": "3m"}),
    ],
)
async def test_ir_scan_plan_mismatch_is_422(
    db: Database,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    override: dict[str, Any],
) -> None:
    _wire_ir_scan(monkeypatch, db)
    captured = _fake_submit(monkeypatch)
    user, strategy_id = await _seed_ir_strategy(db)
    with pytest.raises(HTTPException) as exc:
        await backtest.create_scan(_ir_scan_request(strategy_id=strategy_id, **override), user)
    assert exc.value.status_code == 422
    assert exc.value.detail["code"] == "SCAN_PLAN_MISMATCH"
    assert exc.value.detail["context"]["field"] == field
    assert "raw" not in captured


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("signal_intervals", []),
        ("execution_interval", None),
    ],
)
async def test_ir_scan_missing_plan_field_is_422(
    db: Database,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    value: Any,
) -> None:
    """IR 请求缺省周期由 router 预检拒绝，不静默使用 PLAN。"""
    _wire_ir_scan(monkeypatch, db)
    captured = _fake_submit(monkeypatch)
    user, strategy_id = await _seed_ir_strategy(db)
    with pytest.raises(HTTPException) as exc:
        await backtest.create_scan(
            _ir_scan_request(strategy_id=strategy_id, **{field: value}), user
        )
    assert exc.value.status_code == 422
    assert exc.value.detail["code"] == "SCAN_PLAN_MISMATCH"
    assert exc.value.detail["context"]["field"] == field
    assert "raw" not in captured


async def test_ir_scan_no_scannable_int_param_is_422(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wire_ir_scan(monkeypatch, db)
    _fake_submit(monkeypatch)
    schema = {"rr": {"type": "number", "label": "盈亏比", "default": 2.0}}
    user, strategy_id = await _seed_ir_strategy(
        db, ir_snapshot=_ir_snapshot_payload(schema=schema, params={"rr": 2.0})
    )
    with pytest.raises(HTTPException) as exc:
        await backtest.create_scan(
            _ir_scan_request(strategy_id=strategy_id, grid={"rr": [2]}), user
        )
    assert exc.value.status_code == 422
    assert exc.value.detail["code"] == "SCAN_NO_SCANNABLE_PARAMS"


async def test_ir_scan_shadowed_param_is_422(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wire_ir_scan(monkeypatch, db)
    _fake_submit(monkeypatch)
    ir = _ir_snapshot_payload()
    ir["rules"][0]["params"] = {"lookback": 8}
    user, strategy_id = await _seed_ir_strategy(db, ir_snapshot=ir)
    with pytest.raises(HTTPException) as exc:
        await backtest.create_scan(_ir_scan_request(strategy_id=strategy_id), user)
    assert exc.value.status_code == 422
    assert exc.value.detail["code"] == "SCAN_PARAM_SHADOWED"
    assert exc.value.detail["context"]["param"] == "lookback"


async def test_ir_scan_does_not_create_run(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wire_ir_scan(monkeypatch, db)
    _fake_submit(monkeypatch)

    async def _forbidden(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("扫描不得创建 BacktestRun")

    monkeypatch.setattr(backtest, "create_run", _forbidden)
    user, strategy_id = await _seed_ir_strategy(db)
    result = await backtest.create_scan(_ir_scan_request(strategy_id=strategy_id), user)
    assert result["strategy_id"] == strategy_id
