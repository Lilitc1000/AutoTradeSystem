"""CODE 沙箱 worker 协议、异常隔离、私有访问与 bwrap 边界。"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from futures_trading.common.errors import ValidationError
from futures_trading.common.market_data_dto import Bar
from futures_trading.platform.sandbox import (
    _NPROC_FLOOR,
    SandboxLimits,
    SandboxProcess,
    SandboxUnavailable,
    _probe_nproc_floor,
    build_sandbox_command,
)
from futures_trading.platform.sandbox_protocol import bar_to_payload
from futures_trading.processes import live_sandbox_worker as worker_module
from futures_trading.processes.live_sandbox_worker import LiveCodeWorker

CODE = """
from futures_trading.strategy_sdk import Strategy

class S(Strategy):
    def on_bar(self, ctx, bar):
        ctx.set_phase("ARMED")
        ctx.set_reason("breakout")
        ctx.open(bar.symbol, "LONG", lots=1, reason="breakout")
"""


def _bar(ts: datetime | None = None) -> Bar:
    from decimal import Decimal

    return Bar(
        symbol="rb",
        interval_minutes=1,
        ts=ts or datetime(2026, 11, 17, 9, 1),
        open=Decimal("3500"),
        high=Decimal("3510"),
        low=Decimal("3490"),
        close=Decimal("3505"),
        volume=Decimal("10"),
        contract="rb2601",
    )


def _init(code: str = CODE, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "instance_id": "si-worker",
        "code": code,
        "entrypoints": {"s1": "S"},
        "params": {},
        "state": {},
        "symbols": ["rb"],
        "evaluation_timeframes": ["1m"],
        "history": [],
    }
    payload.update(overrides)
    return payload


def _message(rule_id: str = "s1", *, context: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "type": "bar",
        "rule_id": rule_id,
        "symbol": "rb",
        "bar": bar_to_payload(_bar()),
        "context": context or {"positions": [], "orders": [], "state": {}},
    }


class TestWorkerProtocol:
    def test_bar_produces_action_phase_and_state(self) -> None:
        worker = LiveCodeWorker(_init())
        result = worker.handle_bar(_message())
        assert result["type"] == "result"
        assert result["error"] is None
        assert result["phase"] == "ARMED"
        assert result["reason"] == "breakout"
        assert result["actions"] == [
            {
                "action": "OPEN",
                "symbol": "rb",
                "direction": "LONG",
                "reason": "breakout",
                "lots": 1,
                "stop_loss": None,
                "take_profit": None,
                "intent_id": None,
                "kind": None,
                "trigger_price": None,
                "quantity": None,
                "error": None,
            }
        ]
        assert result["state"]["phase"] == "ARMED"

    def test_protective_update_action_is_transmitted_without_identity(self) -> None:
        """R-08：worker 只透传价/量/kind；实例/账号/合约/归属字段不出现。"""
        code = """
from futures_trading.strategy_sdk import Strategy

class S(Strategy):
    def on_bar(self, ctx, bar):
        ctx.update_protective(
            bar.symbol,
            "STOP_LOSS",
            trigger_price=3490,
            quantity=2,
            reason="tighten",
        )
"""
        worker = LiveCodeWorker(_init(code))
        result = worker.handle_bar(_message())
        assert result["error"] is None
        action = result["actions"][0]
        assert action["action"] == "PROTECTIVE_UPDATE"
        assert action["kind"] == "STOP_LOSS"
        assert action["trigger_price"] == "3490"
        assert action["quantity"] == 2
        assert action["reason"] == "tighten"
        for forbidden in ("instance_id", "account_id", "owner_id", "protective_id", "contract"):
            assert forbidden not in action

    def test_invalid_protective_update_keeps_prior_actions(self) -> None:
        """P1：同 bar 先 close/open 再非法 update，worker 不清空合法动作。"""
        code = """
from futures_trading.strategy_sdk import Strategy

class S(Strategy):
    def on_bar(self, ctx, bar):
        ctx.close(bar.symbol)
        ctx.open(bar.symbol, "LONG", lots=1)
        ctx.update_protective(bar.symbol, "STOP_LOSS", trigger_price=0)
"""
        worker = LiveCodeWorker(_init(code))
        result = worker.handle_bar(_message())
        assert result["error"] is None
        actions = result["actions"]
        assert [action["action"] for action in actions] == [
            "CLOSE",
            "OPEN",
            "PROTECTIVE_UPDATE",
        ]
        assert actions[0]["error"] is None
        assert actions[1]["error"] is None
        assert actions[2]["error"] and "trigger_price" in actions[2]["error"]

    def test_bars_and_indicator_use_closed_history(self) -> None:
        code = """
from futures_trading.strategy_sdk import Strategy

class S(Strategy):
    def on_bar(self, ctx, bar):
        bars = ctx.bars(bar.symbol, "1m", 2)
        value = ctx.indicator("sma", bar.symbol, "1m", period=2)
        ctx.set_reason(f"{len(bars)}:{value.value if value else 'none'}")
"""
        history = [
            {
                "symbol": "rb",
                "timeframe": "1m",
                "bars": [bar_to_payload(_bar(datetime(2026, 11, 17, 9, 0)))],
            }
        ]
        worker = LiveCodeWorker(_init(code, history=history))
        first = worker.handle_bar(_message())
        assert first["error"] is None
        # 历史 1 根 + 本根 = 2 根；两根收盘均为 3505
        assert first["reason"] == "2:3505"

    def test_user_exception_is_isolated_and_worker_survives(self) -> None:
        code = """
from futures_trading.strategy_sdk import Strategy

class S(Strategy):
    def on_bar(self, ctx, bar):
        if ctx.state().get("n") is None:
            ctx.save_state({"n": 1})
            raise RuntimeError("boom")
        ctx.open(bar.symbol, "LONG", lots=1)
"""
        worker = LiveCodeWorker(_init(code))
        failed = worker.handle_bar(_message())
        assert failed["error"] and "boom" in str(failed["error"])
        assert failed["actions"] == []
        ok = worker.handle_bar(_message())
        assert ok["error"] is None
        assert len(ok["actions"]) == 1

    def test_private_access_marks_fatal(self, monkeypatch: pytest.MonkeyPatch) -> None:
        code = """
from futures_trading.strategy_sdk import Strategy

class S(Strategy):
    def on_bar(self, ctx, bar):
        ctx._runtime
"""
        # 静态校验本应拒绝；这里绕过以验证运行时第二道防线。
        monkeypatch.setattr(worker_module, "validate_strategy_code", lambda *a, **k: None)
        monkeypatch.setattr("futures_trading.strategy_sdk.validate_strategy_code", lambda *a, **k: None)
        worker = LiveCodeWorker(_init(code))
        result = worker.handle_bar(_message())
        assert result["private_access"] is True
        assert "SDK_PRIVATE_ACCESS" in str(result["error"])

    @pytest.mark.parametrize(
        "body",
        [
            'f = getattr\n        f(ctx, "_runtime")',
            'object.__getattribute__(ctx, "_runtime")',
        ],
    )
    def test_alias_and_object_paths_are_fatal_at_runtime(self, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
        """即使静态校验被绕过，别名/object 路径也拿不到 runtime 并终止实例。"""
        code = (
            "from futures_trading.strategy_sdk import Strategy\n"
            "\n"
            "class S(Strategy):\n"
            "    def on_bar(self, ctx, bar):\n"
            f"        {body}\n"
        )
        monkeypatch.setattr(worker_module, "validate_strategy_code", lambda *a, **k: None)
        monkeypatch.setattr("futures_trading.strategy_sdk.validate_strategy_code", lambda *a, **k: None)
        worker = LiveCodeWorker(_init(code))
        result = worker.handle_bar(_message())
        assert result["private_access"] is True
        assert "SDK_PRIVATE_ACCESS" in str(result["error"])
        assert result["actions"] == []

    def test_entrypoint_alignment_fails_closed(self) -> None:
        with pytest.raises(ValidationError, match="不存在"):
            LiveCodeWorker(_init(entrypoints={"s1": "Missing"}))

    def test_unknown_rule_and_symbol_return_error(self) -> None:
        worker = LiveCodeWorker(_init())
        assert "未知 rule_id" in str(worker.handle_bar(_message("other"))["error"])
        message = _message()
        message["symbol"] = "i"
        assert "不在 PLAN universe" in str(worker.handle_bar(message)["error"])

    def test_stop_calls_on_stop_without_error(self) -> None:
        worker = LiveCodeWorker(_init())
        worker.handle_bar(_message())
        result = worker.handle_stop()
        assert result["stopped"] is True
        assert result["error"] is None


class TestSandboxBoundary:
    def test_command_unshares_network_and_clears_env(self) -> None:
        argv = build_sandbox_command(worker_module="futures_trading.processes.live_sandbox_worker")
        assert "--unshare-net" in argv and "--clearenv" in argv
        assert "--cap-drop" in argv and "ALL" in argv
        assert "--uid" in argv and "1000" in argv
        assert "PYTHONPATH" in argv and "OPENBLAS_NUM_THREADS" in argv
        assert "futures_trading.processes.live_sandbox_worker" in argv
        # 只读挂载源码，不挂载宿主根目录/数据目录或读写绑定（.env 不在沙箱内）。
        joined = " ".join(argv)
        assert "/app/src" in joined
        assert argv.count("--bind") == 0
        assert "/workspace/backend/data" not in joined
        assert ".env" not in joined

    def test_command_binds_isolated_python_runtime_prefix(self, tmp_path: Path) -> None:
        runtime = tmp_path / "opt" / "hostedtoolcache" / "Python" / "3.12.16" / "x64"
        py = runtime / "bin" / "python"
        py.parent.mkdir(parents=True)
        py.write_text("", encoding="utf-8")
        argv = build_sandbox_command(python=str(py), worker_module="futures_trading.processes.live_sandbox_worker")
        assert any(argv[i : i + 3] == ["--ro-bind", str(runtime), str(runtime)] for i in range(len(argv) - 2))
        assert argv.count("--bind") == 0

    def test_default_limits(self) -> None:
        limits = SandboxLimits()
        assert limits.memory_mb == 512
        assert limits.cpu_seconds == 1800
        assert limits.processes == 64

    def test_preexec_applies_rlimits(self) -> None:
        code = (
            "from futures_trading.platform.sandbox import ("
            "SandboxLimits, sandbox_preexec, _ambient_process_count, _NPROC_FLOOR, _probe_nproc_floor);"
            "import resource;"
            "sandbox_preexec(SandboxLimits(memory_mb=128, processes=7))();"
            "print(resource.getrlimit(resource.RLIMIT_AS)[0]);"
            "print(resource.getrlimit(resource.RLIMIT_NPROC)[0]);"
            "print(_ambient_process_count())"
        )
        completed = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "PYTHONPATH": os.environ.get("PYTHONPATH", "src")},
            timeout=30,
        )
        values = [int(line) for line in completed.stdout.split()]
        assert values[0] == 128 * 1024 * 1024
        # NPROC 是绝对上限，而内核按宿主侧该 uid 的总进程数计数（容器内观测不到）：
        # 上限 = max(当前用量, 常量下限, 探测下限) + processes，否则宿主机一忙沙箱整体起不来。
        ambient = values[2]
        assert values[1] == max(ambient, _NPROC_FLOOR, _probe_nproc_floor()) + 7, (
            "上限应为「当前用量 / 常量下限 / 探测下限」三者较大值再加 processes"
        )

    @pytest.mark.asyncio
    async def test_bwrap_unavailable_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def unavailable(**_kwargs: Any) -> list[str]:
            raise SandboxUnavailable("bwrap 不存在")

        monkeypatch.setattr("futures_trading.platform.sandbox.build_sandbox_command", unavailable)
        sandbox = SandboxProcess(
            instance_id="si-no-bwrap",
            worker_module="futures_trading.processes.live_sandbox_worker",
        )
        with pytest.raises(SandboxUnavailable):
            await sandbox.start(_init())


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="环境无 bwrap")
class TestBwrapIntegration:
    @pytest.mark.asyncio
    async def test_real_bwrap_worker_roundtrip(self) -> None:
        sandbox = SandboxProcess(
            instance_id="si-bwrap",
            worker_module="futures_trading.processes.live_sandbox_worker",
            event_timeout_seconds=15,
        )
        try:
            await sandbox.start(_init())
            ready = await sandbox.next_message(timeout=20)
            assert ready["type"] == "ready"
            result = await sandbox.request(_message())
            assert result["type"] == "result"
            assert result["error"] is None
            assert result["actions"][0]["action"] == "OPEN"
        finally:
            await sandbox.stop()

    @pytest.mark.asyncio
    async def test_sandbox_event_timeout_terminates_blocked_worker(self) -> None:
        code = """
from futures_trading.strategy_sdk import Strategy

class S(Strategy):
    def on_bar(self, ctx, bar):
        while True:
            pass
"""
        sandbox = SandboxProcess(
            instance_id="si-timeout",
            worker_module="futures_trading.processes.live_sandbox_worker",
            event_timeout_seconds=1,
        )
        try:
            await sandbox.start(_init(code))
            await sandbox.next_message(timeout=20)
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(sandbox.request(_message()), timeout=1.5)
        finally:
            await sandbox.stop()
