"""dry-run 核心的真实 bwrap 边界（CODE 只在 worker 执行）。

本文件只在具备 bwrap 的环境（app/validation 容器）执行；无 bwrap 时 skip，
不得用假 worker 冒充部署验收。覆盖：真实 worker 成功、用户代码异常、静态
私有访问拒绝、单事件超时、bwrap 不可用 fail-closed、零总发布副作用。
"""

from __future__ import annotations

import copy
import shutil
from typing import Any

import pytest

from futures_trading.platform.sandbox import SandboxUnavailable
from futures_trading.trading.application.strategy.dry_run.strategy_dry_run import (
    LAYER_SANDBOX,
    LAYER_SIMULATION,
    STRATEGY_DRY_RUN_FAILED,
    STRATEGY_DRY_RUN_TIMEOUT,
    STRATEGY_DRY_RUN_UNAVAILABLE,
    DryRunLimits,
    run_dry_run,
)
from futures_trading.trading.application.strategy.live import (
    strategy_live_code_protective as strategy_live_code_protective,
)
from futures_trading.trading.application.strategy.live import strategy_live_code_sandbox as strategy_live_code_sandbox
from futures_trading.trading.application.strategy.live import strategy_live_runtime as strategy_live_runtime
from futures_trading.trading.infrastructure.messaging.bus import MessageBus

REQUIRES_BWRAP = pytest.mark.skipif(shutil.which("bwrap") is None, reason="环境无 bwrap")

CODE_TRADE = (
    "from futures_trading.strategy_sdk import Strategy\n"
    "\n"
    "class S(Strategy):\n"
    "    def on_bar(self, ctx, bar):\n"
    "        if ctx.position(bar.symbol) is None:\n"
    '            ctx.open(bar.symbol, "LONG", lots=1)\n'
    "        else:\n"
    "            ctx.close(bar.symbol)\n"
)

CODE_RAISES = (
    "from futures_trading.strategy_sdk import Strategy\n"
    "\n"
    "class S(Strategy):\n"
    "    def on_bar(self, ctx, bar):\n"
    '        raise RuntimeError("boom")\n'
)

CODE_INFINITE = (
    "from futures_trading.strategy_sdk import Strategy\n"
    "\n"
    "class S(Strategy):\n"
    "    def on_bar(self, ctx, bar):\n"
    "        while True:\n"
    "            pass\n"
)

CODE_UPDATE_PROTECTIVE = (
    "from futures_trading.strategy_sdk import Strategy\n"
    "\n"
    "class S(Strategy):\n"
    "    def on_bar(self, ctx, bar):\n"
    "        ctx.update_protective(\n"
    '            bar.symbol, "STOP_LOSS", trigger_price=bar.close\n'
    "        )\n"
)


def _plan() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "source": "custom_code",
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "s1",
                "name": "s1",
                "summary": "规则 s1",
                "execution": {"timeframe": "1m", "mode": "next_open"},
            }
        ],
    }


def _run(code: str, *, limits: DryRunLimits | None = None) -> Any:
    return run_dry_run(
        kind="CODE",
        plan=_plan(),
        source_code=code,
        code_entrypoints={"s1": "S"},
        params_schema={},
        params={},
        sample_profile="default",
        limits=limits or DryRunLimits(total_seconds=30, event_seconds=5),
    )


@REQUIRES_BWRAP
@pytest.mark.asyncio
class TestRealBwrapDryRun:
    async def test_code_success_runs_in_worker_without_parent_exec(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # 父进程 code 加载/同步 replay 一旦被调用即失败。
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

        result = await _run(CODE_TRADE)

        assert result.ok is True, result.errors
        assert result.layers[LAYER_SANDBOX].ok is True
        assert result.layers[LAYER_SIMULATION].ok is True
        assert result.sample is not None and result.sample["simulated"] is True
        assert result.actions
        assert any(action.action == "OPEN" and action.status == "EXECUTED" for action in result.actions)

    async def test_user_exception_fails_closed(self) -> None:
        result = await _run(CODE_RAISES)
        assert result.ok is False
        assert result.code == STRATEGY_DRY_RUN_FAILED
        assert result.layers[LAYER_SIMULATION].ok is False
        assert any(error.code == "STATE_INVALID" for error in result.errors)

    async def test_private_access_is_rejected_before_worker(self) -> None:
        code = CODE_TRADE.replace(
            'ctx.open(bar.symbol, "LONG", lots=1)',
            'ctx._runtime.open(bar.symbol, "LONG", lots=1)',
        )
        result = await _run(code)
        assert result.ok is False
        assert result.code == STRATEGY_DRY_RUN_FAILED
        assert any(error.code == "SDK_PRIVATE_ACCESS" for error in result.errors)
        assert LAYER_SANDBOX not in result.layers

    async def test_event_timeout_terminates_worker(self) -> None:
        result = await _run(
            CODE_INFINITE,
            limits=DryRunLimits(total_seconds=20, event_seconds=0.5),
        )
        assert result.ok is False
        assert result.code == STRATEGY_DRY_RUN_TIMEOUT
        assert result.errors and result.errors[0].code == STRATEGY_DRY_RUN_TIMEOUT

    async def test_zero_bus_publish_during_success(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def forbidden_publish(*_args: Any, **_kwargs: Any) -> None:
            raise AssertionError("dry-run 不得发布任何总线消息")

        monkeypatch.setattr(MessageBus, "publish", forbidden_publish)
        result = await _run(CODE_TRADE)
        assert result.ok is True, result.errors

    async def test_update_protective_runs_without_service_side_effects(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """真实 worker 产生 PROTECTIVE_UPDATE；dry-run 不触碰保护单 service/DB。"""

        async def forbidden(*_args: Any, **_kwargs: Any) -> None:
            raise AssertionError("dry-run 不得调用保护单 service 或写拒绝事件")

        monkeypatch.setattr(
            strategy_live_code_protective.protective_service,
            "update_strategy_protective_order",
            forbidden,
        )
        monkeypatch.setattr(
            strategy_live_code_protective.protective_service,
            "record_strategy_protective_update_rejection",
            forbidden,
        )
        result = await _run(CODE_UPDATE_PROTECTIVE)
        assert result.ok is True, result.errors
        assert result.layers[LAYER_SIMULATION].ok is True

    async def test_default_template_dry_run_passes_with_60m_interval(self) -> None:
        """默认模板用 ``ctx.bars(symbol, ctx.interval)``；60m 不得变成 1h。

        回归：batch5 全量 E2E ``strategy_wizard_create`` 的模板创建被 dry-run
        422 阻断——``ctx.interval`` 返回 ``1h``，而 evaluation_timeframes 存
        ``60m``，触发 ``周期 '1h' 不在评估周期内``。
        """
        from futures_trading.trading.application.strategy import default_strategies as default_strategies
        from futures_trading.trading.application.strategy.contract.prepare import (
            prepare_template_contract,
        )

        template = default_strategies.get_template(default_strategies.DEFAULT_TEMPLATE_KEY)
        assert template is not None
        prepared = prepare_template_contract(template, universe=None, params=None)
        result = await run_dry_run(
            kind=prepared.kind,
            plan=prepared.plan,
            source_code=prepared.code,
            code_entrypoints=prepared.code_entrypoints,
            params_schema=prepared.params_schema,
            params=prepared.params,
            sample_profile="default",
            limits=DryRunLimits(total_seconds=30, event_seconds=5),
        )
        assert result.ok is True, result.errors
        assert all(error.code != "STATE_INVALID" for error in result.errors)
        assert result.sample is not None
        assert "60m" in result.sample["timeframes"]


@pytest.mark.asyncio
async def test_bwrap_unavailable_fails_closed_without_parent_exec(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """bwrap 缺失/无权限必须 UNAVAILABLE，不得回退父进程执行用户代码。"""

    def unavailable(**_kwargs: Any) -> Any:
        raise SandboxUnavailable("bwrap 不可用")

    monkeypatch.setattr(strategy_live_code_sandbox, "SandboxProcess", unavailable)
    monkeypatch.setattr(
        strategy_live_code_sandbox,
        "load_code_entrypoints",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("parent exec")),
    )
    result = await _run(CODE_TRADE)
    assert result.ok is False
    assert result.code == STRATEGY_DRY_RUN_UNAVAILABLE
    assert result.layers[LAYER_SANDBOX].ok is False
    assert LAYER_SIMULATION not in result.layers


AUTO_SDK_CODE = (
    "from futures_trading.strategy_sdk import Strategy, CodeContext, Bar\n"
    "\n"
    "class S(Strategy):\n"
    "    def on_start(self, ctx: CodeContext) -> None:\n"
    "        m = ctx.membership()\n"
    "        ctx.log('auto-start:' + ','.join(sorted(m.active)) + ':' + str(m.entry_blocked))\n"
    "    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:\n"
    "        m = ctx.membership()\n"
    "        inst = ctx.instrument(bar.symbol)\n"
    "        ctx.log(\n"
    "            'auto-bar:' + bar.symbol + ':' + ','.join(sorted(m.active))\n"
    "            + ':' + (inst.name if inst is not None else 'none')\n"
    "        )\n"
)


@REQUIRES_BWRAP
@pytest.mark.asyncio
async def test_auto_universe_code_dry_run_uses_synthetic_active_membership() -> None:
    """auto PLAN/CODE 通过 dry-run：固定合成 rb/i/TA 标记 active，不改冻结 PLAN。"""
    plan = _plan()
    plan["universe"] = {
        "mode": "auto_turnover",
        "eligibility_groups": ["RETAIL"],
        "window_trading_days": 20,
        "min_avg_turnover_yuan": 2_000_000_000,
    }
    snapshot = copy.deepcopy(plan)
    result = await run_dry_run(
        kind="CODE",
        plan=plan,
        source_code=AUTO_SDK_CODE,
        code_entrypoints={"s1": "S"},
        params_schema={},
        params={},
        sample_profile="default",
        limits=DryRunLimits(total_seconds=30, event_seconds=5),
    )
    assert result.ok is True, [error.message for error in result.errors]
    assert result.sample is not None
    assert result.sample["symbols"] == ["rb", "i", "TA"]
    logs = [item["message"] for item in result.logs]
    assert any("auto-start:TA,i,rb:False" in message for message in logs), logs
    for symbol in ("rb", "i", "TA"):
        matched = [
            message
            for message in logs
            if message.startswith(f"auto-bar:{symbol}:TA,i,rb:") and not message.endswith(":none")
        ]
        assert matched, logs
    # 冻结输入未变：仍是 auto policy（不是合成 symbols）。
    assert plan == snapshot
    assert plan["universe"]["mode"] == "auto_turnover"


@REQUIRES_BWRAP
@pytest.mark.asyncio
async def test_template_auto_universe_dry_run_passes_with_synthetic_members() -> None:
    """模板 + universe_policy 生成的 auto PLAN 能走真实 dry-run（CODE）。"""
    from futures_trading.trading.application.strategy import default_strategies
    from futures_trading.trading.application.strategy.contract.prepare import prepare_template_contract

    template = default_strategies.get_template(default_strategies.DEFAULT_TEMPLATE_KEY)
    assert template is not None
    policy = {
        "mode": "auto_turnover",
        "eligibility_groups": ["RETAIL", "GATE_100K"],
        "window_trading_days": 20,
        "min_avg_turnover_yuan": 2_000_000_000,
        "evaluation": "after_close",
        "effective": "next_trading_day_first_session",
        "removed_policy": "exit_only",
    }
    prepared = prepare_template_contract(
        template,
        universe=None,
        params={"fast_window": 8},
        universe_policy=policy,
    )
    assert prepared.kind == "CODE"
    assert prepared.plan["universe"] == policy
    assert "symbols" not in prepared.plan["universe"]
    assert prepared.params["fast_window"] == 8 and prepared.params["slow_window"] == 34
    result = await run_dry_run(
        kind=prepared.kind,
        plan=prepared.plan,
        source_code=prepared.code or "",
        code_entrypoints=prepared.code_entrypoints,
        params_schema=prepared.params_schema,
        params=prepared.params,
        sample_profile="default",
        limits=DryRunLimits(total_seconds=30, event_seconds=5),
    )
    assert result.ok is True, result.errors
    assert result.sample is not None
    assert result.sample["symbols"] == ["rb", "i", "TA"]
    assert result.sample["timeframes"] == ["15m", "60m"]
