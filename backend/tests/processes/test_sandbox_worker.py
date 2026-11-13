"""M4-F-2：bwrap 沙箱启动/隔离烟测。

需要 root + bwrap（strategy_core 容器为 bwrap 开启了 SYS_ADMIN/seccomp=unconfined）；
CI 普通用户环境自动跳过；失败时不能把用户代码放回主进程。
"""

from __future__ import annotations

import os
import shutil
from datetime import datetime
from pathlib import Path

import pytest

from futures_trading.sandbox import SANDBOX_TZ, SandboxProcess, build_sandbox_command

PROBE_CODE = """
from futures_trading.strategy_sdk import Strategy, Context, Bar

class Probe(Strategy):
    name = "probe"
    supported_intervals = ("15m",)

    def on_bar(self, ctx: Context, bar: Bar) -> None:
        pass

    def on_start(self, ctx) -> None:
        os = __import__("os")
        from datetime import datetime
        print("ENV", sorted(os.environ))
        print("TZ", os.environ.get("TZ"))
        print("NOW", datetime.now().isoformat())
        try:
            socket = __import__("socket")
            socket.create_connection(("1.1.1.1", 80), timeout=1)
            print("NET_OPEN")
        except Exception as exc:
            print("NET_BLOCKED", type(exc).__name__)
        try:
            open("/workspace/.devcontainer/.env").read()
            print("SECRET_READ")
        except Exception as exc:
            print("SECRET_BLOCKED", type(exc).__name__)
"""


def _sandbox_available() -> bool:
    return os.geteuid() == 0 and shutil.which("bwrap") is not None


def test_command_preserves_container_timezone() -> None:
    """F-54：clearenv 后必须显式注入容器时区，禁止沙箱回退 UTC。"""
    argv = build_sandbox_command()
    tz_index = argv.index("TZ")
    assert argv[tz_index - 1] == "--setenv"
    assert argv[tz_index + 1] == SANDBOX_TZ
    assert "--clearenv" in argv
    if Path("/etc/localtime").exists():
        assert "/etc/localtime" in argv


def test_command_has_no_secret_env() -> None:
    argv = build_sandbox_command()
    joined = " ".join(argv)
    assert "--unshare-net" in argv
    assert "--clearenv" in argv
    assert "--uid" in argv
    assert "/app/src" in argv
    assert "DATABASE_URL" not in joined
    assert "REDIS_URL" not in joined


@pytest.mark.asyncio
@pytest.mark.skipif(not _sandbox_available(), reason="需要 root + bwrap 才能跑沙箱隔离测试")
async def test_worker_has_no_env_network_or_host_secret() -> None:
    sandbox = SandboxProcess(instance_id="probe")
    try:
        await sandbox.start(
            {
                "instance_id": "probe",
                "strategy_code": PROBE_CODE,
                "params": {},
                "subscriptions": [{"symbol": "rb", "interval": "15m"}],
                "mode": "BACKTEST",
                "capital_slice": "1000000",
                "slice_peak": "1000000",
                "daily_pnl": "0",
                "state": {},
                "positions": [],
                "recovering": False,
                "bars": [],
            }
        )
        async for message in sandbox.messages():
            if message.get("type") == "error":
                pytest.fail(message.get("error", "sandbox error"))
            if message.get("type") != "ready":
                continue
            logs = " ".join(str(item.get("message", "")) for item in message.get("logs") or [])
            assert "NET_BLOCKED" in logs
            assert "SECRET_BLOCKED" in logs
            assert "DATABASE_URL" not in logs
            assert "REDIS_URL" not in logs
            return
        pytest.fail("worker 未返回 ready")
    finally:
        await sandbox.stop()
        await sandbox.close()


@pytest.mark.asyncio
@pytest.mark.skipif(not _sandbox_available(), reason="需要 root + bwrap 才能跑沙箱时区测试")
async def test_worker_now_matches_host_timezone() -> None:
    """F-54：沙箱内 datetime.now() 必须与宿主（容器 TZ）一致，而不是 UTC。"""
    sandbox = SandboxProcess(instance_id="tz-probe")
    try:
        await sandbox.start(
            {
                "instance_id": "tz-probe",
                "strategy_code": PROBE_CODE,
                "params": {},
                "subscriptions": [{"symbol": "rb", "interval": "15m"}],
                "mode": "BACKTEST",
                "capital_slice": "1000000",
                "slice_peak": "1000000",
                "daily_pnl": "0",
                "state": {},
                "positions": [],
                "recovering": False,
                "bars": [],
            }
        )
        async for message in sandbox.messages():
            if message.get("type") == "error":
                pytest.fail(message.get("error", "sandbox error"))
            if message.get("type") != "ready":
                continue
            host_now = datetime.now()
            lines = [
                str(item.get("message", "")) for item in message.get("logs") or []
            ]
            assert any(line == f"TZ {SANDBOX_TZ}" for line in lines), lines
            now_lines = [line for line in lines if line.startswith("NOW ")]
            assert now_lines, lines
            sandbox_now = datetime.fromisoformat(now_lines[-1].removeprefix("NOW "))
            # 宿主与沙箱同机执行，允许秒级调度误差；UTC 偏差约 8 小时必被拦下。
            assert abs((sandbox_now - host_now).total_seconds()) < 120, (
                sandbox_now,
                host_now,
            )
            return
        pytest.fail("worker 未返回 ready")
    finally:
        await sandbox.stop()
        await sandbox.close()
