"""M4-F-2：bwrap 沙箱启动/隔离烟测。

需要 root + bwrap（strategy_core 容器为 bwrap 开启了 SYS_ADMIN/seccomp=unconfined）；
CI 普通用户环境自动跳过；失败时不能把用户代码放回主进程。
"""

from __future__ import annotations

import os
import shutil

import pytest

from futures_trading.sandbox import SandboxProcess, build_sandbox_command

PROBE_CODE = """
from futures_trading.strategy_sdk import Strategy, Context, Bar

class Probe(Strategy):
    name = "probe"
    supported_intervals = ("15m",)

    def on_bar(self, ctx: Context, bar: Bar) -> None:
        pass

    def on_start(self, ctx) -> None:
        os = __import__("os")
        print("ENV", sorted(os.environ))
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
