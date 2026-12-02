"""批次 2-B：dry-run 核心的真实 bwrap 边界（CODE 只在 worker 执行）。

本文件只在具备 bwrap 的环境（app/validation 容器）执行；无 bwrap 时 skip，
不得用假 worker 冒充部署验收。覆盖：真实 worker 成功、用户代码异常、静态
私有访问拒绝、单事件超时、bwrap 不可用 fail-closed、零总发布副作用。
"""

from __future__ import annotations

import shutil
from typing import Any

import pytest

from futures_trading.sandbox import SandboxUnavailable
from futures_trading.trading.application import strategy_live_runtime
from futures_trading.trading.application.strategy_dry_run import (
    LAYER_SANDBOX,
    LAYER_SIMULATION,
    STRATEGY_DRY_RUN_FAILED,
    STRATEGY_DRY_RUN_TIMEOUT,
    STRATEGY_DRY_RUN_UNAVAILABLE,
    DryRunLimits,
    run_dry_run,
)
from futures_trading.trading.infrastructure.messaging.bus import MessageBus

REQUIRES_BWRAP = pytest.mark.skipif(
    shutil.which("bwrap") is None, reason="环境无 bwrap"
)

CODE_TRADE = (
    "from futures_trading.strategy_sdk import Strategy\n"
    "\n"
    "class S(Strategy):\n"
    "    def on_bar(self, ctx, bar):\n"
    "        if ctx.position(bar.symbol) is None:\n"
    "            ctx.open(bar.symbol, \"LONG\", lots=1)\n"
    "        else:\n"
    "            ctx.close(bar.symbol)\n"
)

CODE_RAISES = (
    "from futures_trading.strategy_sdk import Strategy\n"
    "\n"
    "class S(Strategy):\n"
    "    def on_bar(self, ctx, bar):\n"
    "        raise RuntimeError(\"boom\")\n"
)

CODE_INFINITE = (
    "from futures_trading.strategy_sdk import Strategy\n"
    "\n"
    "class S(Strategy):\n"
    "    def on_bar(self, ctx, bar):\n"
    "        while True:\n"
    "            pass\n"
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
    async def test_code_success_runs_in_worker_without_parent_exec(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 父进程 code 加载/同步 replay 一旦被调用即失败。
        monkeypatch.setattr(
            strategy_live_runtime,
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
        assert any(
            action.action == "OPEN" and action.status == "EXECUTED"
            for action in result.actions
        )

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

    async def test_zero_bus_publish_during_success(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def forbidden_publish(*_args: Any, **_kwargs: Any) -> None:
            raise AssertionError("dry-run 不得发布任何总线消息")

        monkeypatch.setattr(MessageBus, "publish", forbidden_publish)
        result = await _run(CODE_TRADE)
        assert result.ok is True, result.errors


@pytest.mark.asyncio
async def test_bwrap_unavailable_fails_closed_without_parent_exec(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """bwrap 缺失/无权限必须 UNAVAILABLE，不得回退父进程执行用户代码。"""

    def unavailable(**_kwargs: Any) -> Any:
        raise SandboxUnavailable("bwrap 不可用")

    monkeypatch.setattr(strategy_live_runtime, "SandboxProcess", unavailable)
    monkeypatch.setattr(
        strategy_live_runtime,
        "load_code_entrypoints",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("parent exec")),
    )
    result = await _run(CODE_TRADE)
    assert result.ok is False
    assert result.code == STRATEGY_DRY_RUN_UNAVAILABLE
    assert result.layers[LAYER_SANDBOX].ok is False
    assert LAYER_SIMULATION not in result.layers
