"""IR 参数扫描契约与执行：预检/网格/遮蔽/候选/失败/响应同构。"""

from __future__ import annotations

import threading
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from futures_trading.common.instrument_registry import get_instrument
from futures_trading.common.market_data_dto import Bar
from futures_trading.trading.application.roll import RollBook
from futures_trading.trading.application.strategy.backtest import scan_ir
from futures_trading.trading.application.strategy.backtest.backtest_service import (
    IrBacktestInputs,
)
from futures_trading.trading.application.strategy.backtest.scan import (
    ScanCandidate,
    ScanExecution,
    ScanPlan,
    ScanRequestError,
    build_scan_response,
    candidate_result_row,
)
from futures_trading.trading.application.strategy.backtest.scan_ir import (
    execute_ir_scan,
    normalize_ir_scan,
)
from futures_trading.trading.application.strategy.backtest.scan_sandbox import (
    ScanExecutionCancelled,
    ScanExecutionTimeout,
)
from futures_trading.trading.domain.strategy_ir.validator import validate_ir
from futures_trading.trading.domain.strategy_plan.validator import validate_plan
from tests.support.cost import legacy_cost_model

INT_SCHEMA = {
    "lookback": {
        "type": "int",
        "label": "回看窗口",
        "default": 10,
        "min": 2,
        "max": 50,
    }
}


def _ir_scan_plan() -> dict[str, Any]:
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


def _ir_payload(
    *,
    schema: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    rule_params: dict[str, Any] | None = None,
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
                "params": dict(rule_params or {}),
            }
        ],
        "position_policy": {
            "ownership": "open_rule",
            "reverse": False,
            "stack": False,
            "adopt_external": False,
            "max_open_per_symbol": 1,
        },
        "params_schema": dict(schema if schema is not None else INT_SCHEMA),
        "params": dict(params if params is not None else {"lookback": 10}),
    }


def _raw(plan: dict[str, Any], ir: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    """规范化后的 worker 请求（含真实 hash，便于校验快照一致性）。"""
    plan_result = validate_plan(plan, mode="ir")
    ir_result = validate_ir(ir, plan=plan_result.normalized_plan)
    normalized_plan = plan_result.normalized_plan
    normalized_ir = ir_result.normalized_ir
    payload: dict[str, Any] = {
        "strategy_kind": "IR",
        "strategy_id": "stg-ir",
        "strategy_version": 3,
        "strategy_name": "IR demo",
        "symbols": list(normalized_plan["universe"]["symbols"]),
        "signal_intervals": list(normalized_plan["timeframes"]["evaluation"]),
        "execution_interval": normalized_plan["timeframes"]["execution"],
        "plan": normalized_plan,
        "ir": normalized_ir,
        "plan_hash": plan_result.plan_hash,
        "compiled_hash": ir_result.compiled_hash,
        "base_params": dict(normalized_ir.get("params") or {}),
        "params_schema": dict(normalized_ir.get("params_schema") or {}),
        "params": {},
        "grid": {"lookback": [5, 10]},
    }
    payload.update(overrides)
    return payload


def _error(raw: dict[str, Any], code: str) -> ScanRequestError:
    with pytest.raises(ScanRequestError) as exc:
        normalize_ir_scan(raw)
    assert exc.value.code == code
    return exc.value


class _FakeRuntime:
    """记录候选实际参数的最小 runtime 替身。"""

    instances: list[dict[str, Any]] = []

    def __init__(self, **kwargs: Any) -> None:
        self.ir = kwargs["ir"]
        _FakeRuntime.instances.append(self.ir)


class _FakeEngine:
    """按候选 params 决定成功/失败的引擎替身；不重放行情。"""

    fail_on: dict[str, Any] | None = None

    def __init__(
        self,
        runtime: Any,
        bars: Any,
        *,
        roll_book: Any = None,
        roll_mode: str = "auto",
    ) -> None:
        del bars, roll_book, roll_mode
        self.runtime = runtime

    def run(self, *, cancel_check: Any = None) -> Any:
        if cancel_check is not None:
            cancel_check()
        params = self.runtime.ir.get("params") or {}
        if self.fail_on is not None and all(
            params.get(key) == value for key, value in self.fail_on.items()
        ):
            raise RuntimeError("candidate boom")
        return SimpleNamespace(equity_curve=[], trades=[])


def _fake_inputs() -> IrBacktestInputs:
    return IrBacktestInputs(
        bars={}, instruments={}, roll_book=RollBook({}), contract_map=None
    )


def _execute_fake(
    monkeypatch: pytest.MonkeyPatch,
    raw: dict[str, Any],
    *,
    fail_on: dict[str, Any] | None = None,
    **kwargs: Any,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    _FakeRuntime.instances = []
    _FakeEngine.fail_on = fail_on
    monkeypatch.setattr(scan_ir, "IrRuntime", _FakeRuntime)
    monkeypatch.setattr(scan_ir, "IrBacktestEngine", _FakeEngine)
    plan = normalize_ir_scan(raw)
    result = execute_ir_scan(
        plan, _fake_inputs(), legacy_cost_model(), **kwargs
    )
    return result, list(_FakeRuntime.instances)


class TestIrScanPreflight:
    def test_success_uses_plan_snapshot(self) -> None:
        plan = normalize_ir_scan(_raw(_ir_scan_plan(), _ir_payload()))
        assert plan.symbols == ("rb",)
        assert plan.signal_intervals == ("15m",)
        assert plan.execution_interval == "1m"
        assert plan.roll_adjust == "none"
        assert plan.strategy_id == "stg-ir"
        assert plan.strategy_version == 3
        assert len(plan.candidates) == 2
        assert {candidate.signal_interval for candidate in plan.candidates} == {"15m"}

    def test_multi_evaluation_uses_shortest_interval(self) -> None:
        """多评估周期：顶层保留完整列表，行 signal_interval 取最短周期。"""
        plan = _ir_scan_plan()
        plan["timeframes"]["evaluation"] = ["3m", "15m"]
        ir = _ir_payload()
        ir["timeframes"]["evaluation"] = ["3m", "15m"]
        ir["rules"][0]["timeframes"] = ["3m", "15m"]
        ir["rules"][0]["conditions"] = {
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
            ],
        }
        normalized = normalize_ir_scan(_raw(plan, ir))
        assert normalized.signal_intervals == ("3m", "15m")
        assert {
            candidate.signal_interval for candidate in normalized.candidates
        } == {"3m"}

    def test_candidate_params_are_cartesian_product(self) -> None:
        schema = {
            "lookback": {"type": "int", "label": "回看", "default": 10, "min": 1},
            "atr": {"type": "int", "label": "ATR", "default": 2, "min": 1},
            "scale": {"type": "int", "label": "倍数", "default": 1, "min": 1},
        }
        raw = _raw(
            _ir_scan_plan(),
            _ir_payload(schema=schema, params={"lookback": 10, "atr": 2, "scale": 1}),
            grid={"lookback": [5, 10], "atr": [2, 3]},
            params={"scale": 4},
        )
        plan = normalize_ir_scan(raw)
        assert len(plan.candidates) == 4
        assert {candidate.params["scale"] for candidate in plan.candidates} == {4}
        combos = {(candidate.params["lookback"], candidate.params["atr"]) for candidate in plan.candidates}
        assert combos == {(5, 2), (5, 3), (10, 2), (10, 3)}

    @pytest.mark.parametrize(
        "non_int_field",
        [
            {"rr": {"type": "number", "label": "盈亏比", "default": 2.0}},
            {"flag": {"type": "bool", "label": "开关", "default": True}},
            {"mode": {"type": "string", "label": "模式", "default": "a"}},
            {"mode": {"type": "enum", "label": "模式", "default": "a", "options": ["a", "b"]}},
        ],
    )
    def test_int_only_rejects_non_int_grid(
        self, non_int_field: dict[str, Any]
    ) -> None:
        name = next(iter(non_int_field))
        schema = {**INT_SCHEMA, **non_int_field}
        params = {"lookback": 10, name: non_int_field[name]["default"]}
        exc = _error(
            _raw(_ir_scan_plan(), _ir_payload(schema=schema, params=params), grid={name: [1]}),
            "SCAN_GRID_INVALID",
        )
        assert exc.context.get("param") == name

    def test_no_scannable_int_param_is_rejected(self) -> None:
        schema = {"rr": {"type": "number", "label": "盈亏比", "default": 2.0}}
        exc = _error(
            _raw(_ir_scan_plan(), _ir_payload(schema=schema, params={"rr": 2.0}), grid={"rr": [2]}),
            "SCAN_NO_SCANNABLE_PARAMS",
        )
        # 有 int 字段但网格指向非 int 字段 → 仍按 SCAN_GRID_INVALID 拒绝。
        mixed = {**INT_SCHEMA, "rr": {"type": "number", "label": "盈亏比", "default": 2.0}}
        grid_exc = _error(
            _raw(
                _ir_scan_plan(),
                _ir_payload(schema=mixed, params={"lookback": 10, "rr": 2.0}),
                grid={"rr": [2]},
            ),
            "SCAN_GRID_INVALID",
        )
        assert grid_exc.context["param"] == "rr"
        assert exc.context["strategy_id"] == "stg-ir"

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("symbols", []),
            ("signal_intervals", []),
            ("execution_interval", None),
            ("execution_interval", ""),
        ],
    )
    def test_missing_plan_request_fields_are_rejected(
        self, field: str, value: Any
    ) -> None:
        """IR 请求必须显式携带 PLAN 三项；缺失/空不得静默采用 PLAN。"""
        raw = _raw(_ir_scan_plan(), _ir_payload())
        raw[field] = value
        exc = _error(raw, "SCAN_PLAN_MISMATCH")
        assert exc.context["field"] == field

    def test_signal_interval_order_must_match_plan(self) -> None:
        plan = _ir_scan_plan()
        plan["timeframes"]["evaluation"] = ["3m", "15m"]
        ir = _ir_payload()
        ir["timeframes"]["evaluation"] = ["3m", "15m"]
        ir["rules"][0]["timeframes"] = ["3m", "15m"]
        ir["rules"][0]["conditions"] = {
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
            ],
        }
        raw = _raw(plan, ir)
        raw["signal_intervals"] = list(reversed(raw["signal_intervals"]))
        exc = _error(raw, "SCAN_PLAN_MISMATCH")
        assert exc.context["field"] == "signal_intervals"

    @pytest.mark.parametrize(
        ("field", "overrides"),
        [
            ("symbols", {"symbols": ["hc"]}),
            ("signal_intervals", {"signal_intervals": ["1m"]}),
            ("execution_interval", {"execution_interval": "15m"}),
        ],
    )
    def test_plan_request_mismatch_is_rejected(
        self, field: str, overrides: dict[str, Any]
    ) -> None:
        exc = _error(_raw(_ir_scan_plan(), _ir_payload(), **overrides), "SCAN_PLAN_MISMATCH")
        assert exc.context["field"] == field

    def test_shadowed_grid_param_is_rejected(self) -> None:
        exc = _error(
            _raw(_ir_scan_plan(), _ir_payload(rule_params={"lookback": 8})), "SCAN_PARAM_SHADOWED"
        )
        assert exc.context["param"] == "lookback"
        assert exc.context["rule_ids"] == ["demo"]

    def test_plan_and_ir_hash_mismatch_are_rejected(self) -> None:
        _error(_raw(_ir_scan_plan(), _ir_payload(), plan_hash="0" * 64), "PLAN_HASH_MISMATCH")
        _error(_raw(_ir_scan_plan(), _ir_payload(), compiled_hash="0" * 64), "IR_SNAPSHOT_MISMATCH")

    def test_missing_snapshot_is_rejected(self) -> None:
        raw = _raw(_ir_scan_plan(), _ir_payload())
        raw.pop("plan")
        _error(raw, "SCAN_PLAN_MISMATCH")

    def test_grid_limits_are_kept(self) -> None:
        schema = {
            name: {"type": "int", "label": name, "default": 1, "min": 1}
            for name in ("a", "b", "c")
        }
        params = {name: 1 for name in schema}
        _error(
            _raw(
                _ir_scan_plan(),
                _ir_payload(schema=schema, params=params),
                grid={"a": [1], "b": [2], "c": [3]},
            ),
            "SCAN_GRID_INVALID",
        )
        _error(
            _raw(_ir_scan_plan(), _ir_payload(), grid={"lookback": list(range(2, 23))}),
            "SCAN_TOO_MANY_CANDIDATES",
        )
        schema2 = {
            "a": {"type": "int", "label": "a", "default": 1, "min": 1},
            "b": {"type": "int", "label": "b", "default": 1, "min": 1},
        }
        _error(
            _raw(
                _ir_scan_plan(),
                _ir_payload(schema=schema2, params={"a": 1, "b": 1}),
                grid={"a": list(range(1, 21)), "b": list(range(1, 21))},
            ),
            "SCAN_TOO_MANY_CANDIDATES",
        )

    def test_start_after_end_is_rejected(self) -> None:
        _error(
            _raw(
                _ir_scan_plan(),
                _ir_payload(),
                start_date="2026-01-10",
                end_date="2026-01-05",
            ),
            "SCAN_GRID_INVALID",
        )


class TestIrScanExecution:
    def test_success_response_matches_code_schema(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        result, runtimes = _execute_fake(monkeypatch, _raw(_ir_scan_plan(), _ir_payload()))
        assert result["strategy_id"] == "stg-ir"
        assert result["strategy_version"] == 3
        assert result["candidate_count"] == result["evaluated_count"] == 2
        assert result["partial"] is False
        assert [row["params"]["lookback"] for row in result["results"]] == ["10", "5"]
        assert len(runtimes) == 2

        code_plan = ScanPlan(
            symbols=("rb",),
            signal_intervals=("15m",),
            execution_interval="1m",
            roll_adjust="ratio",
            grid={"fast_window": (5,)},
            candidates=(),
            initial_capital=Decimal("1000000"),
            risk_per_trade_pct=Decimal("0.01"),
            stop_multiplier=Decimal("2"),
            start_date=None,
            end_date=None,
            strategy_code="code",
            strategy_name="code",
            code_hash="h" * 64,
        )
        code_response = build_scan_response(
            code_plan, ScanExecution(results=[], failures=[])
        )
        assert set(result) == set(code_response)
        metrics = SimpleNamespace(
            total_return_pct=Decimal("0"),
            max_drawdown_pct=Decimal("0"),
            sharpe=Decimal("0"),
            round_trips=0,
        )
        row_keys = set(
            candidate_result_row(
                ScanCandidate(candidate_index=0, signal_interval="15m", params={}),
                "1m",
                metrics,
            )
        )
        assert set(result["results"][0]) == row_keys

    def test_partial_failure_is_isolated(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        result, _runtimes = _execute_fake(
            monkeypatch,
            _raw(_ir_scan_plan(), _ir_payload(), grid={"lookback": [5, 7, 10]}),
            fail_on={"lookback": 7},
        )
        assert len(result["results"]) == 2
        assert result["partial"] is True
        assert result["failures"][0]["code"] == "CANDIDATE_FAILED"
        assert result["failures"][0]["params"]["lookback"] == "7"

    def test_all_candidates_failed_is_422(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(scan_ir, "IrRuntime", _FakeRuntime)
        monkeypatch.setattr(scan_ir, "IrBacktestEngine", _FakeEngine)
        _FakeEngine.fail_on = {}

        class _BoomEngine(_FakeEngine):
            def run(self, *, cancel_check: Any = None) -> Any:
                del cancel_check
                raise RuntimeError("boom")

        monkeypatch.setattr(scan_ir, "IrBacktestEngine", _BoomEngine)
        plan = normalize_ir_scan(_raw(_ir_scan_plan(), _ir_payload()))
        with pytest.raises(ScanRequestError) as exc:
            execute_ir_scan(plan, _fake_inputs(), legacy_cost_model())
        assert exc.value.code == "SCAN_ALL_CANDIDATES_FAILED"
        assert len(exc.value.context["failures"]) == 2

    def test_cancel_event_aborts_before_candidate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(scan_ir, "IrRuntime", _FakeRuntime)
        monkeypatch.setattr(scan_ir, "IrBacktestEngine", _FakeEngine)
        event = threading.Event()
        event.set()
        plan = normalize_ir_scan(_raw(_ir_scan_plan(), _ir_payload()))
        with pytest.raises(ScanExecutionCancelled):
            execute_ir_scan(
                plan, _fake_inputs(), legacy_cost_model(), cancel_event=event
            )

    def test_exec_timeout_aborts_before_candidate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(scan_ir, "IrRuntime", _FakeRuntime)
        monkeypatch.setattr(scan_ir, "IrBacktestEngine", _FakeEngine)
        clock = iter([0.0, 10.0])
        monkeypatch.setattr(scan_ir, "monotonic", lambda: next(clock))
        plan = normalize_ir_scan(_raw(_ir_scan_plan(), _ir_payload()))
        with pytest.raises(ScanExecutionTimeout):
            execute_ir_scan(
                plan, _fake_inputs(), legacy_cost_model(), exec_timeout_seconds=0.1
            )

    def test_real_engine_runs_candidates(self) -> None:
        """真实 IrBacktestEngine 冒烟：候选只读复用行情，指标行可解析。"""
        from datetime import UTC, datetime, timedelta

        base = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)

        def _bar(minutes: int, index: int) -> Bar:
            price = Decimal(str(3500 + index))
            return Bar(
                symbol="rb",
                interval_minutes=minutes,
                ts=base + timedelta(minutes=index * minutes),
                open=price,
                high=price + Decimal("5"),
                low=price - Decimal("5"),
                close=price,
                volume=Decimal("100"),
                contract="rb2510",
            )

        inputs = IrBacktestInputs(
            bars={
                ("rb", "15m"): [_bar(15, index) for index in range(4)],
                ("rb", "1m"): [_bar(1, index) for index in range(60)],
            },
            instruments={"rb": get_instrument("rb")},
            roll_book=RollBook({}),
            contract_map=None,
        )
        plan = normalize_ir_scan(_raw(_ir_scan_plan(), _ir_payload()))
        result = execute_ir_scan(plan, inputs, legacy_cost_model())
        assert result["candidate_count"] == result["evaluated_count"] == 2
        assert result["partial"] is False
        assert result["results"]
