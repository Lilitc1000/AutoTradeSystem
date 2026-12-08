"""批次 2-B：策略 dry-run 核心（静态/沙箱替身/IR replay/fake broker/零副作用）。

真实 bwrap 用例在 ``tests/processes/test_strategy_dry_run_bwrap.py``；本文件
用替身 sandbox 覆盖分层结果与错误映射，并断言不调用父进程执行路径、不引入
DB/Redis/总线写入口。
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import json
from collections.abc import Callable
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import pytest

from futures_trading.platform.sandbox import SandboxUnavailable
from futures_trading.trading.application.strategy.dry_run import dry_run_samples as dry_run_samples
from futures_trading.trading.application.strategy.dry_run import strategy_dry_run as strategy_dry_run
from futures_trading.trading.application.strategy.dry_run.dry_run_samples import SAMPLE_START
from futures_trading.trading.application.strategy.dry_run.strategy_dry_run import (
    DRY_RUN_SAMPLE_UNAVAILABLE,
    LAYER_SANDBOX,
    LAYER_SIMULATION,
    LAYER_STATIC,
    STRATEGY_DRY_RUN_FAILED,
    STRATEGY_DRY_RUN_TIMEOUT,
    STRATEGY_DRY_RUN_TOO_LARGE,
    STRATEGY_DRY_RUN_UNAVAILABLE,
    DryRunLimits,
    run_dry_run,
)
from futures_trading.trading.application.strategy.live import (
    strategy_live_code_protective as strategy_live_code_protective,
)
from futures_trading.trading.application.strategy.live import strategy_live_code_sandbox as strategy_live_code_sandbox
from futures_trading.trading.application.strategy.live import strategy_live_runtime as strategy_live_runtime
from futures_trading.trading.application.strategy.live.strategy_live_runtime import load_live_spec

BASE = SAMPLE_START

CODE_OPEN = (
    "from futures_trading.strategy_sdk import Strategy\n"
    "\n"
    "class S(Strategy):\n"
    "    def on_bar(self, ctx, bar):\n"
    "        ctx.open(bar.symbol, \"LONG\", lots=1)\n"
)

CODE_TWO_RULES = (
    "from futures_trading.strategy_sdk import Strategy\n"
    "\n"
    "class S1(Strategy):\n"
    "    def on_bar(self, ctx, bar):\n"
    "        ctx.open(bar.symbol, \"LONG\", lots=1)\n"
    "\n"
    "class S2(Strategy):\n"
    "    def on_bar(self, ctx, bar):\n"
    "        ctx.open(bar.symbol, \"LONG\", lots=1)\n"
)

CODE_UPDATE_PROTECTIVE = (
    "from futures_trading.strategy_sdk import Strategy\n"
    "\n"
    "class S(Strategy):\n"
    "    def on_bar(self, ctx, bar):\n"
    "        ctx.update_protective(\n"
    "            bar.symbol, \"STOP_LOSS\", trigger_price=bar.close\n"
    "        )\n"
)


def _plan(
    symbols: list[str] | None = None,
    *,
    source: str = "custom_code",
    evaluation: list[str] | None = None,
    execution: str = "1m",
    rule_ids: list[str] | None = None,
) -> dict[str, Any]:
    symbols = symbols or ["rb"]
    evaluation = evaluation or ["15m"]
    rule_ids = rule_ids or ["s1"]
    return {
        "schema_version": 1,
        "source": source,
        "universe": {"mode": "symbols", "symbols": symbols},
        "timeframes": {"execution": execution, "evaluation": evaluation},
        "rules": [
            {
                "id": rule_id,
                "name": rule_id,
                "summary": f"规则 {rule_id}",
                "execution": {"timeframe": execution, "mode": "next_open"},
            }
            for rule_id in rule_ids
        ],
    }


def _condition() -> dict[str, Any]:
    return {
        "op": "CMP",
        "left": {"kind": "BAR_FIELD", "field": "close", "tf": "15m"},
        "cmp": "GT",
        "right": {"kind": "CONST", "value": "0"},
    }


def _ir() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "s1",
                "enabled": True,
                "symbols": None,
                "timeframes": ["15m"],
                "evaluate_on": ["15m"],
                "conditions": _condition(),
                "actions": [{"type": "OPEN", "direction": "LONG", "lots": 1}],
                "execution": {"mode": "next_open"},
                "cooldown": {
                    "after_open_bars": 0,
                    "after_close_bars": 0,
                    "scope": "entry",
                },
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


def _code_inputs(
    *,
    source_code: str = CODE_OPEN,
    entrypoints: dict[str, str] | None = None,
    plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "kind": "CODE",
        "plan": plan or _plan(),
        "source_code": source_code,
        "code_entrypoints": entrypoints or {"s1": "S"},
        "params_schema": {},
        "params": {},
    }


def _ir_inputs() -> dict[str, Any]:
    return {
        "kind": "IR",
        "plan": _plan(source="form_generated"),
        "ir": _ir(),
        "params_schema": {},
        "params": {},
    }


class _FakeSandbox:
    """替身 worker：按 handler 返回结果，不启动 bwrap。"""

    instances: list[_FakeSandbox] = []

    def __init__(
        self,
        *,
        handler: Callable[[dict[str, Any]], Any],
        **kwargs: Any,
    ) -> None:
        self.handler = handler
        self.kwargs = kwargs
        self.worker_module = kwargs.get("worker_module")
        self.data_dir = kwargs.get("data_dir")
        self.init: dict[str, Any] | None = None
        self.requests: list[dict[str, Any]] = []
        self.stopped = False
        _FakeSandbox.instances.append(self)

    async def start(self, payload: dict[str, Any]) -> None:
        self.init = payload

    async def next_message(self, **_kwargs: Any) -> dict[str, Any]:
        return {"type": "ready", "entrypoints": ["s1"]}

    async def request(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.requests.append(payload)
        result = self.handler(payload)
        if inspect.isawaitable(result):
            return cast(dict[str, Any], await result)
        return cast(dict[str, Any], result)

    async def stop(self) -> None:
        self.stopped = True

    async def close(self) -> None:
        self.stopped = True


def _open_result(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "result",
        "rule_id": payload.get("rule_id"),
        "symbol": payload.get("symbol"),
        "actions": [
            {
                "action": "OPEN",
                "symbol": payload.get("symbol"),
                "direction": "LONG",
                "reason": "sample",
                "lots": 1,
            }
        ],
        "logs": [{"level": "INFO", "message": "sample log"}],
        "state": {"phase": "ARMED"},
        "phase": "ARMED",
        "reason": "sample",
        "error": None,
        "private_access": False,
    }


def _protective_update_result(payload: dict[str, Any]) -> dict[str, Any]:
    """模拟 worker 把 ``ctx.update_protective`` 透传为 PROTECTIVE_UPDATE。"""
    return {
        "type": "result",
        "rule_id": payload.get("rule_id"),
        "symbol": payload.get("symbol"),
        "actions": [
            {
                "action": "PROTECTIVE_UPDATE",
                "symbol": payload.get("symbol"),
                "kind": "STOP_LOSS",
                "trigger_price": "3000",
                "reason": "sample",
            }
        ],
        "logs": [],
        "state": {},
        "phase": None,
        "reason": "",
        "error": None,
        "private_access": False,
    }


def _install_fake_sandbox(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[dict[str, Any]], Any],
) -> list[_FakeSandbox]:
    _FakeSandbox.instances = []

    def factory(**kwargs: Any) -> _FakeSandbox:
        return _FakeSandbox(handler=handler, **kwargs)

    monkeypatch.setattr(strategy_live_code_sandbox, "SandboxProcess", factory)
    return _FakeSandbox.instances


@pytest.mark.asyncio
class TestStaticLayer:
    async def test_invalid_code_fails_static_before_sandbox(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        created = _install_fake_sandbox(monkeypatch, _open_result)
        result = await run_dry_run(
            **_code_inputs(source_code="def broken(:\n"),
            sample_profile="minimal",
        )
        assert result.ok is False
        assert result.verdict == "FAIL"
        assert result.code == STRATEGY_DRY_RUN_FAILED
        assert result.layers[LAYER_STATIC].ok is False
        assert result.errors and result.errors[0].layer == LAYER_STATIC
        # 静态层失败不得启动 worker。
        assert created == []

    async def test_private_access_is_rejected_statically(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        code = CODE_OPEN.replace(
            'ctx.open(bar.symbol, "LONG", lots=1)',
            'ctx._runtime.open(bar.symbol, "LONG", lots=1)',
        )
        created = _install_fake_sandbox(monkeypatch, _open_result)
        result = await run_dry_run(
            **_code_inputs(source_code=code), sample_profile="minimal"
        )
        assert result.ok is False
        assert result.code == STRATEGY_DRY_RUN_FAILED
        assert any(error.code == "SDK_PRIVATE_ACCESS" for error in result.errors)
        assert created == []

    async def test_entrypoint_mismatch_is_static_failure(self) -> None:
        result = await run_dry_run(
            **_code_inputs(entrypoints={"other": "S"}),
            sample_profile="minimal",
        )
        assert result.ok is False
        assert result.layers[LAYER_STATIC].ok is False
        assert any(error.code == "PLAN_RULE_MISMATCH" for error in result.errors)

    async def test_oversized_source_is_too_large(self) -> None:
        result = await run_dry_run(
            **_code_inputs(source_code=CODE_OPEN + "\n# " + "x" * 500),
            sample_profile="minimal",
            limits=DryRunLimits(max_source_bytes=100),
        )
        assert result.ok is False
        assert result.code == STRATEGY_DRY_RUN_TOO_LARGE
        assert result.errors[0].code == STRATEGY_DRY_RUN_TOO_LARGE

    async def test_unknown_sample_profile_is_invalid(self) -> None:
        result = await run_dry_run(
            **_code_inputs(), sample_profile="huge"
        )
        assert result.ok is False
        assert result.code == STRATEGY_DRY_RUN_FAILED
        assert result.errors[0].code == "DRY_RUN_INPUT_INVALID"

    async def test_sample_unavailable_when_symbol_has_no_metadata(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def missing(symbol: str) -> Any:
            raise KeyError(symbol)

        monkeypatch.setattr(dry_run_samples, "get_instrument", missing)
        result = await run_dry_run(
            **_code_inputs(), sample_profile="default"
        )
        assert result.ok is False
        assert result.code == DRY_RUN_SAMPLE_UNAVAILABLE
        assert result.errors[0].code == DRY_RUN_SAMPLE_UNAVAILABLE


@pytest.mark.asyncio
class TestCodeSimulationWithFakeSandbox:
    async def test_success_runs_code_in_sandbox_and_fills(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        created = _install_fake_sandbox(monkeypatch, _open_result)
        # 父进程执行路径一旦被调用就让用例失败。
        monkeypatch.setattr(
            strategy_live_code_sandbox,
            "load_code_entrypoints",
            lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("parent exec")),
        )
        monkeypatch.setattr(
            strategy_live_runtime.CodeLiveRuntime,
            "on_signal_bar",
            lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("parent replay")),
        )

        result = await run_dry_run(
            **_code_inputs(),
            sample_profile="default",
            limits=DryRunLimits(total_seconds=10, event_seconds=2),
        )

        assert result.ok is True, result.errors
        assert result.verdict == "PASS"
        assert result.layers[LAYER_SANDBOX].ok is True
        assert result.layers[LAYER_SIMULATION].ok is True
        assert result.sample is not None and result.sample["simulated"] is True
        assert result.actions and any(
            action.action == "OPEN" and action.status == "EXECUTED"
            for action in result.actions
        )
        # D3：worker 初始 history 必须为空，避免未来 bar 泄漏。
        assert created and created[0].init is not None
        assert created[0].init["history"] == []
        assert created[0].worker_module == (
            "futures_trading.processes.live_sandbox_worker"
        )
        assert created[0].data_dir is None

    async def test_update_protective_is_skipped_without_db_side_effects(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """含 ctx.update_protective 的 CODE dry-run 在无 DB 下 PASS 且零写。"""
        created = _install_fake_sandbox(monkeypatch, _protective_update_result)

        async def forbidden_update(**_kwargs: Any) -> None:
            raise AssertionError("dry-run 不得调用保护单更新 service")

        async def forbidden_reject(**_kwargs: Any) -> None:
            raise AssertionError("dry-run 不得写保护单拒绝事件（audit/risk）")

        monkeypatch.setattr(
            strategy_live_code_protective.protective_service,
            "update_strategy_protective_order",
            forbidden_update,
        )
        monkeypatch.setattr(
            strategy_live_code_protective.protective_service,
            "record_strategy_protective_update_rejection",
            forbidden_reject,
        )

        result = await run_dry_run(
            **_code_inputs(source_code=CODE_UPDATE_PROTECTIVE),
            sample_profile="default",
        )

        assert result.ok is True, result.errors
        assert result.verdict == "PASS"
        assert result.layers[LAYER_SIMULATION].ok is True
        # 必须真的把动作驱动到父进程，否则上面的零调用断言是空洞的。
        assert created and created[0].requests
        assert not any(
            error.code.startswith("PROTECTIVE") for error in result.errors
        )

    async def test_worker_exception_fails_simulation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_sandbox(
            monkeypatch,
            lambda _payload: {
                "type": "result",
                "actions": [],
                "logs": [],
                "state": {},
                "error": "RuntimeError: boom",
                "private_access": False,
            },
        )
        result = await run_dry_run(
            **_code_inputs(), sample_profile="default"
        )
        assert result.ok is False
        assert result.code == STRATEGY_DRY_RUN_FAILED
        assert result.layers[LAYER_SIMULATION].ok is False
        assert any(error.code == "STATE_INVALID" for error in result.errors)

    async def test_private_access_result_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_sandbox(
            monkeypatch,
            lambda _payload: {
                "type": "result",
                "actions": [],
                "logs": [],
                "state": {},
                "error": "SDK_PRIVATE_ACCESS: ctx._runtime",
                "private_access": True,
            },
        )
        result = await run_dry_run(
            **_code_inputs(), sample_profile="default"
        )
        assert result.ok is False
        assert result.code == STRATEGY_DRY_RUN_FAILED
        assert any(error.code == "SDK_PRIVATE_ACCESS" for error in result.errors)

    async def test_event_timeout_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def slow(_payload: dict[str, Any]) -> dict[str, Any]:
            await asyncio.sleep(0.2)
            return _open_result(_payload)

        _install_fake_sandbox(monkeypatch, slow)
        result = await run_dry_run(
            **_code_inputs(),
            sample_profile="default",
            limits=DryRunLimits(total_seconds=5, event_seconds=0.01),
        )
        assert result.ok is False
        assert result.code == STRATEGY_DRY_RUN_TIMEOUT
        assert result.errors[0].code == STRATEGY_DRY_RUN_TIMEOUT

    async def test_sandbox_unavailable_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def unavailable(**_kwargs: Any) -> _FakeSandbox:
            raise SandboxUnavailable("bwrap 不存在")

        monkeypatch.setattr(strategy_live_code_sandbox, "SandboxProcess", unavailable)
        result = await run_dry_run(
            **_code_inputs(), sample_profile="default"
        )
        assert result.ok is False
        assert result.code == STRATEGY_DRY_RUN_UNAVAILABLE
        assert result.layers[LAYER_SANDBOX].ok is False

    async def test_risk_denied_fails_simulation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_sandbox(monkeypatch, _open_result)
        result = await run_dry_run(
            **{
                **_code_inputs(),
                "params": {"risk": {"max_symbol_margin_pct": "0.000001"}},
            },
            sample_profile="default",
            initial_capital=Decimal("1000"),
        )
        assert result.ok is False
        assert result.code == STRATEGY_DRY_RUN_FAILED
        assert any(error.code == "RISK_DENIED" for error in result.errors)
        assert any(action.status == "REJECTED" for action in result.actions)

    async def test_cross_rule_ownership_conflict_fails_simulation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_sandbox(monkeypatch, _open_result)
        plan = _plan(rule_ids=["s1", "s2"])
        result = await run_dry_run(
            **_code_inputs(
                source_code=CODE_TWO_RULES,
                entrypoints={"s1": "S1", "s2": "S2"},
                plan=plan,
            ),
            sample_profile="default",
        )
        assert result.ok is False
        assert any(error.code == "OWNERSHIP_CONFLICT" for error in result.errors)

    async def test_minimal_profile_only_runs_sandbox_layer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_sandbox(monkeypatch, _open_result)
        result = await run_dry_run(
            **_code_inputs(), sample_profile="minimal"
        )
        assert result.ok is True, result.errors
        assert LAYER_SANDBOX in result.layers
        assert LAYER_SIMULATION not in result.layers
        assert result.sample is not None
        assert result.sample["profile"] == "minimal"


@pytest.mark.asyncio
class TestIrReplay:
    async def test_ir_replay_success(self) -> None:
        result = await run_dry_run(**_ir_inputs(), sample_profile="default")
        assert result.ok is True, result.errors
        assert result.layers[LAYER_STATIC].ok is True
        assert result.layers[LAYER_SANDBOX].ok is True
        assert result.layers[LAYER_SIMULATION].ok is True
        assert result.sample is not None and result.sample["simulated"] is True
        assert result.actions
        # 响应可 JSON 序列化（2-C 传输层要求）。
        json.dumps(result.to_dict())

    async def test_ir_minimal_profile_runs_single_bar(self) -> None:
        result = await run_dry_run(**_ir_inputs(), sample_profile="minimal")
        assert result.ok is True, result.errors
        assert result.sample is not None
        assert result.sample["profile"] == "minimal"
        assert result.sample["bars"] == 1

    async def test_ir_replay_exception_maps_to_failed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(_self: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("replay exploded")

        monkeypatch.setattr(
            strategy_live_runtime.IrLiveRuntime, "replay", boom
        )
        result = await run_dry_run(**_ir_inputs(), sample_profile="default")
        assert result.ok is False
        assert result.code == STRATEGY_DRY_RUN_FAILED
        assert any(error.code == "DRY_RUN_REPLAY_ERROR" for error in result.errors)

    async def test_saved_snapshot_path_uses_load_live_spec_from_snapshot(self) -> None:
        spec = load_live_spec(
            instance_id="si-dry",
            kind="IR",
            plan=_plan(source="form_generated"),
            ir=_ir(),
            params_schema={},
            params={},
        )
        instance = SimpleNamespace(
            instance_id="si-dry",
            runtime_kind="IR",
            plan_snapshot=spec.plan,
            plan_hash=spec.plan_hash,
            ir_snapshot=spec.ir,
            compiled_hash=spec.compiled_hash,
            runtime_config=spec.runtime_config,
            account_id=7,
            capital_slice=Decimal("1000000"),
        )
        version = SimpleNamespace(
            kind="IR",
            plan=spec.plan,
            plan_hash=spec.plan_hash,
            ir=spec.ir,
            compiled_hash=spec.compiled_hash,
            params_schema={},
            params={},
        )
        result = await run_dry_run(
            instance=instance, version=version, sample_profile="default"
        )
        assert result.ok is True, result.errors


class TestDryRunGate:
    """保存/启动门禁：含 PROTECTIVE_UPDATE 的 CODE 不再判 STRATEGY_DRY_RUN_FAILED。"""

    @pytest.mark.asyncio
    async def test_save_and_start_gate_accept_update_protective_code(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from futures_trading.trading.application.strategy.dry_run import gate as gate

        _install_fake_sandbox(monkeypatch, _protective_update_result)

        class _RealDryRunClient:
            async def submit(self, request: Any) -> dict[str, Any]:
                result = await run_dry_run(
                    kind=request.kind,
                    plan=request.plan,
                    ir=request.ir,
                    source_code=request.source_code,
                    code_entrypoints=request.code_entrypoints,
                    params_schema=request.params_schema,
                    params=request.params,
                    runtime_config=request.runtime_config,
                    expected_plan_hash=request.expected_plan_hash,
                    expected_compiled_hash=request.expected_compiled_hash,
                    expected_code_hash=request.expected_code_hash,
                    account_id=request.account_id,
                    initial_capital=Decimal(request.initial_capital),
                    sample_profile=request.sample_profile,
                )
                return result.to_dict()

        prepared = SimpleNamespace(
            kind="CODE",
            plan=_plan(),
            ir=None,
            code=CODE_UPDATE_PROTECTIVE,
            code_entrypoints={"s1": "S"},
            params_schema={},
            params={},
            plan_hash=None,
            compiled_hash=None,
            code_hash=None,
        )
        # 保存门禁：失败会抛 StrategyDryRunError。
        await gate.ensure_prepared_dry_run(
            prepared, client=_RealDryRunClient()
        )

        instance = SimpleNamespace(
            instance_id="inst-dry",
            runtime_kind="CODE",
            plan_snapshot=_plan(),
            plan_hash=None,
            runtime_config={
                "evaluation_timeframes": ["15m"],
                "execution_timeframe": "1m",
            },
            capital_slice=Decimal("1000000"),
        )
        version = SimpleNamespace(
            plan=_plan(),
            plan_hash=None,
            code=CODE_UPDATE_PROTECTIVE,
            code_entrypoints={"s1": "S"},
            code_hash=None,
            params_schema={},
            params={},
        )
        # 启动门禁：失败会抛 StrategyDryRunError（不进 STARTING）。
        await gate.ensure_instance_dry_run(
            instance, version, client=_RealDryRunClient()
        )


class TestRiskParserParity:
    def test_dry_run_risk_parser_matches_production(self) -> None:
        """本地解析只为避开 DB import；口径必须与生产 parse_risk_config 一致。"""
        from futures_trading.trading.application.risk_protection import (
            RiskConfigError,
            parse_risk_config,
        )
        from futures_trading.trading.application.strategy.dry_run.strategy_dry_run import (
            _DryRunRiskConfigError,
            _parse_dry_run_risk,
        )

        cases: list[dict[str, Any] | None] = [
            None,
            {},
            {"risk": None},
            {"risk": {}},
            {"risk": {"max_symbol_margin_pct": "0.5"}},
            {"risk": {"max_total_margin_pct": None}},
            {"risk": {"max_symbol_margin_pct": 0.25, "max_total_margin_pct": 1}},
            {"risk": {"max_symbol_margin_pct": "0.000001"}},
        ]
        for params in cases:
            expected = parse_risk_config(params)
            actual = _parse_dry_run_risk(params)
            assert actual.max_symbol_margin_pct == expected.max_symbol_margin_pct
            assert actual.max_total_margin_pct == expected.max_total_margin_pct

        invalid: list[dict[str, Any]] = [
            {"risk": "bad"},
            {"risk": {"unknown": "1"}},
            {"risk": {"max_symbol_margin_pct": True}},
            {"risk": {"max_symbol_margin_pct": "0"}},
            {"risk": {"max_symbol_margin_pct": "1.1"}},
            {"risk": {"max_symbol_margin_pct": "0.0000001"}},
            {"risk": {"max_symbol_margin_pct": ""}},
        ]
        for params in invalid:
            with pytest.raises(RiskConfigError):
                parse_risk_config(params)
            with pytest.raises(_DryRunRiskConfigError):
                _parse_dry_run_risk(params)


class TestZeroSideEffects:
    def test_module_does_not_import_db_redis_or_bus_writers(self) -> None:
        tree = ast.parse(inspect.getsource(strategy_dry_run))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
        forbidden = (
            "sqlalchemy",
            "redis",
            "asyncpg",
            "futures_trading.trading.infrastructure",
            "futures_trading.trading.application.execution.order_outbox",
            "futures_trading.trading.application.strategy.live.strategy_live_store",
        )
        for module in imported:
            assert not any(
                module == item or module.startswith(item + ".") for item in forbidden
            ), module

    def test_module_has_no_trade_order_publish_entry(self) -> None:
        source = inspect.getsource(strategy_dry_run)
        for marker in (
            "publish_order_command",
            "publish_intent",
            "order_outbox.",
            "persist_intents",
        ):
            assert marker not in source
