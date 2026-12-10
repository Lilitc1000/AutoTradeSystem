"""参数扫描预检：按策略版本 params_schema 校验网格参数。"""

from __future__ import annotations

import json
import sys
from typing import Any

import pytest

from futures_trading.trading.application.strategy.backtest import scan as scan_module
from futures_trading.trading.application.strategy.backtest.scan import (
    ScanRequestError,
    normalize_scan,
)
from futures_trading.trading.application.strategy.default_strategies import (
    TREND_ATR_PARAMS_SCHEMA,
)

STRATEGY_CODE = "class Demo:\n    pass\n"


def _scan_raw(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "symbols": ["rb"],
        "signal_intervals": ["day"],
        "execution_interval": "day",
        "strategy_code": STRATEGY_CODE,
        "strategy_name": "demo",
        "code_hash": "h" * 64,
        "base_params": {"fast_window": 12, "slow_window": 34, "atr_window": 18},
        "params_schema": TREND_ATR_PARAMS_SCHEMA,
        "grid": {"fast_window": [5, 10]},
    }
    payload.update(overrides)
    return payload


def _scan_raises(raw: dict[str, Any], match: str) -> ScanRequestError:
    with pytest.raises(ScanRequestError, match=match) as exc:
        normalize_scan(raw)
    assert exc.value.code == "SCAN_GRID_INVALID"
    return exc.value


class TestGridSchemaValidation:
    def test_custom_int_param_is_scannable(self) -> None:
        schema = {"lookback": {"type": "int", "label": "回看", "default": 10, "min": 5, "max": 50}}
        plan = normalize_scan(
            _scan_raw(params_schema=schema, grid={"lookback": [10, 20]})
        )
        assert plan.grid == {"lookback": (10, 20)}
        assert len(plan.candidates) == 2
        assert {candidate.params["lookback"] for candidate in plan.candidates} == {10, 20}

    def test_default_fast_slow_atr_params_still_pass(self) -> None:
        plan = normalize_scan(
            _scan_raw(grid={"fast_window": [5, 10], "slow_window": [20, 30]})
        )
        assert plan.grid == {"fast_window": (5, 10), "slow_window": (20, 30)}
        assert len(plan.candidates) == 4

    def test_unknown_param_is_rejected(self) -> None:
        exc = _scan_raises(_scan_raw(grid={"not_in_schema": [1]}), "不在策略定义中")
        assert exc.context.get("param") == "not_in_schema"

    @pytest.mark.parametrize(
        "schema",
        [
            {"stop_multiplier": {"type": "float", "label": "倍数", "default": 2}},
            {"mode": {"type": "string", "label": "模式", "default": "a"}},
            {"flag": {"type": "bool", "label": "开关", "default": True}},
            {"mode": {"type": "enum", "label": "模式", "options": ["a", "b"]}},
        ],
    )
    def test_non_int_schema_param_is_rejected(self, schema: dict[str, Any]) -> None:
        name = next(iter(schema))
        _scan_raises(_scan_raw(params_schema=schema, grid={name: [1]}), "不是整数类型")

    def test_bare_default_schema_infers_int_but_rejects_float(self) -> None:
        int_plan = normalize_scan(
            _scan_raw(params_schema={"lookback": 10}, grid={"lookback": [5, 10]})
        )
        assert int_plan.grid == {"lookback": (5, 10)}
        _scan_raises(
            _scan_raw(params_schema={"ratio": 1.5}, grid={"ratio": [1]}),
            "不是整数类型",
        )

    @pytest.mark.parametrize("value", [4, 51])
    def test_value_outside_min_max_is_rejected(self, value: int) -> None:
        schema = {"lookback": {"type": "int", "label": "回看", "min": 5, "max": 50}}
        _scan_raises(_scan_raw(params_schema=schema, grid={"lookback": [value]}), "不能")

    def test_integer_value_is_not_limited_to_positive(self) -> None:
        schema = {"offset": {"type": "int", "label": "偏移", "min": -5, "max": 5}}
        plan = normalize_scan(_scan_raw(params_schema=schema, grid={"offset": [-3, 0, 3]}))
        assert plan.grid == {"offset": (-3, 0, 3)}

    def test_bool_grid_value_is_rejected(self) -> None:
        _scan_raises(_scan_raw(grid={"fast_window": [True]}), "必须是整数")

    def test_grid_limits_are_kept(self) -> None:
        with pytest.raises(ScanRequestError, match="超过上限") as exc:
            normalize_scan(
                _scan_raw(
                    grid={
                        "fast_window": [1],
                        "slow_window": [2],
                        "atr_window": [3],
                    }
                )
            )
        assert exc.value.code == "SCAN_GRID_INVALID"
        with pytest.raises(ScanRequestError, match="超过上限") as exc:
            normalize_scan(_scan_raw(grid={"fast_window": list(range(2, 23))}))
        assert exc.value.code == "SCAN_TOO_MANY_CANDIDATES"


def _stub_sandbox_error(
    monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any]
) -> None:
    """把 bwrap 命令替换为直接输出结构化 error JSONL 的本机子进程。"""
    line = json.dumps(payload, ensure_ascii=True)
    script = (
        "import sys\n"
        "sys.stdin.readline()\n"
        f"sys.stdout.write({line!r} + '\\n')\n"
        "sys.stdout.flush()\n"
    )
    monkeypatch.setattr(scan_module, "ensure_cache_readable", lambda: None)
    monkeypatch.setattr(scan_module, "sandbox_preexec", lambda _limits: None)
    monkeypatch.setattr(
        scan_module,
        "build_sandbox_command",
        lambda **_kwargs: [sys.executable, "-c", script],
    )


def test_run_sandboxed_scan_rebuilds_structured_scan_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """父进程识别子进程结构化 error，重建 ScanRequestError（不压成 ValidationError）。"""
    failures = [
        {"candidate_index": 0, "code": "CANDIDATE_FAILED", "message": "boom"},
        {"candidate_index": 1, "code": "CANDIDATE_FAILED", "message": "boom"},
    ]
    _stub_sandbox_error(
        monkeypatch,
        {
            "type": "error",
            "error": {
                "status_code": 422,
                "code": "SCAN_ALL_CANDIDATES_FAILED",
                "message": "2 个候选全部失败",
                "context": {"candidate_count": 2, "failures": failures},
            },
        },
    )

    with pytest.raises(ScanRequestError, match="2 个候选全部失败") as exc:
        scan_module.run_sandboxed_scan(_scan_raw(), {})

    assert exc.value.status_code == 422
    assert exc.value.code == "SCAN_ALL_CANDIDATES_FAILED"
    assert exc.value.context["candidate_count"] == 2
    assert exc.value.context["failures"] == failures


def test_run_sandboxed_scan_keeps_string_error_as_internal_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """旧字符串 error 仍按内部错误 fail-closed，不猜测状态码。"""
    from futures_trading.common.errors import ValidationError

    _stub_sandbox_error(
        monkeypatch, {"type": "error", "error": "RuntimeError: boom"}
    )
    with pytest.raises(ValidationError, match="RuntimeError: boom"):
        scan_module.run_sandboxed_scan(_scan_raw(), {})


def test_run_sandboxed_scan_rebuilds_preflight_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预检/数据缺失类 ScanRequestError 同样保留原 code/context。"""
    _stub_sandbox_error(
        monkeypatch,
        {
            "type": "error",
            "error": {
                "status_code": 422,
                "code": "SCAN_DATA_MISSING",
                "message": "品种 rb 无 day 历史数据",
                "context": {"symbol": "rb", "interval": "day", "cycle": "signal"},
            },
        },
    )

    with pytest.raises(ScanRequestError, match="无 day 历史数据") as exc:
        scan_module.run_sandboxed_scan(_scan_raw(), {})

    assert exc.value.status_code == 422
    assert exc.value.code == "SCAN_DATA_MISSING"
    assert exc.value.context == {"symbol": "rb", "interval": "day", "cycle": "signal"}
