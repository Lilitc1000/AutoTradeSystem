"""B8-E：旧 live 入口与旧 pending 写入路径退役的静态/结构回归。

这些断言防止后续改动把旧 ``strategy_worker``、旧 sandbox supervisor 分支
或旧 pending 表写回 live 路径。LEGACY 行为由 service/router 测试覆盖，
这里只守住“入口不存在”。
"""

from __future__ import annotations

import importlib.util
import inspect
from pathlib import Path

from futures_trading.platform.sandbox import SandboxProcess, build_sandbox_command
from futures_trading.processes import strategy_core

_SRC = Path(__file__).resolve().parents[2] / "src" / "futures_trading"


def test_legacy_strategy_worker_module_is_removed() -> None:
    assert importlib.util.find_spec("futures_trading.processes.strategy_worker") is None
    assert not (_SRC / "processes" / "strategy_worker.py").exists()


def test_supervisor_has_no_legacy_sandbox_entrypoints() -> None:
    supervisor = strategy_core.StrategySupervisor
    for name in (
        "_consume_worker",
        "_consume_bars",
        "_consume_fills",
        "_monitor",
        "_watchdog",
    ):
        assert not hasattr(supervisor, name), name


def test_sandbox_requires_explicit_worker_module() -> None:
    """旧 worker 默认值必须消失，避免漏传时静默回退。"""
    for func in (build_sandbox_command, SandboxProcess.__init__):
        parameter = inspect.signature(func).parameters["worker_module"]
        assert parameter.default is inspect.Parameter.empty


def test_live_code_does_not_write_archived_pending_table() -> None:
    markers = (
        "INSERT INTO strategy_pending_signals",
        "UPDATE strategy_pending_signals",
        "DELETE FROM strategy_pending_signals",
        "FROM strategy_pending_signals",
    )
    offenders: list[str] = []
    for path in _SRC.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if any(marker in text for marker in markers):
            offenders.append(str(path.relative_to(_SRC)))
    assert offenders == []
