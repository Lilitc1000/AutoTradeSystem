"""maintenance 测试共享替身（非 test_ 文件，避免 pytest 收集）。

FakeRunner / FakeLockRedis / _control / 隔离 fixture 由 test_maintenance.py
与 test_maintenance_roll_map.py 共用，避免重复定义触发 ratchet test-helpers 门禁。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from futures_trading.processes import maintenance


class FakeLockRedis:
    """最小锁 Redis 替身：SET NX EX + token compare-delete。"""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.deleted: list[str] = []
        self.set_error: Exception | None = None

    def set(self, key: str, value: str, **_options: object) -> bool:
        if self.set_error is not None:
            raise self.set_error
        if _options.get("nx") and key in self.values:
            return False
        self.values[key] = value
        return True

    def eval(self, _script: str, _numkeys: int, key: str, token: str) -> int:
        if self.values.get(key) == token:
            self.values.pop(key, None)
            return 1
        return 0

    def get(self, key: str) -> str | None:
        return self.values.get(key)

    def delete(self, key: str) -> int:
        self.deleted.append(key)
        self.values.pop(key, None)
        return 1

    def close(self) -> None:
        return None


class FakeRunner:
    """按命令关键词返回预设结果并记录调用顺序。"""

    def __init__(self, results: dict[str, bool] | None = None) -> None:
        self.results = results or {}
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str]) -> bool:
        self.calls.append(cmd)
        text = " ".join(cmd)
        for key, ok in self.results.items():
            if key in text:
                return ok
        return True

    @property
    def steps(self) -> list[str]:
        return [" ".join(cmd) for cmd in self.calls]


class RollStatusRunner(FakeRunner):
    """在 refresh_roll_data 子进程成功时写 --status-json，供 maintenance 解析。"""

    def __init__(self, payload: dict[str, object], results: dict[str, bool] | None = None) -> None:
        super().__init__(results)
        self.payload = payload

    def __call__(self, cmd: list[str]) -> bool:
        ok = super().__call__(cmd)
        if ok and "refresh_roll_data.py" in " ".join(cmd):
            index = cmd.index("--status-json")
            Path(cmd[index + 1]).write_text(json.dumps(self.payload, ensure_ascii=False), encoding="utf-8")
        return ok


def _control() -> tuple[list[str], Callable[[str], None]]:
    actions: list[str] = []

    def control(action: str) -> None:
        actions.append(action)

    return actions, control


def _recording_clearer(
    cleared: list[tuple[str, list[dict[str, Any]]]],
) -> Callable[[Any, str, list[dict[str, Any]]], int]:
    def clearer(_client: Any, symbol: str, snapshot: list[dict[str, Any]]) -> int:
        cleared.append((symbol, snapshot))
        return 1

    return clearer


@pytest.fixture(autouse=True)
def _isolated_roll_map(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """映射默认指向 tmp 新鲜文件，避免测试依赖仓库真实 data/ 与网络。

    映射日期与 TRADING_DAY 一致 → 默认 SKIP；需要触发的用例自行覆盖。
    末根/末桶完整性默认通过：真实检查会读仓库 data/bars 且依赖当日实盘数据，
    流程单测只关心门禁分支；检查逻辑本身由 TestLastBarIntegrity 直接测函数。
    """
    path = tmp_path / "main_contract_history.json"
    path.write_text(json.dumps({"rb": {"2026-11-06": "rb2601"}}), encoding="utf-8")
    monkeypatch.setattr(maintenance, "ROLL_MAP_PATH", path)
    # 一致性完整报告默认写真实 data/acceptance；单测隔离到 tmp，避免污染。
    monkeypatch.setattr(maintenance, "DERIVED_CONSISTENCY_REPORT_DIR", tmp_path / "consistency")
    monkeypatch.setenv(maintenance.ROLL_MAP_ENV, "1")
    # TQ 合约主数据同步默认启用；既有流程用例默认关闭，专测自行启用。
    monkeypatch.setenv(maintenance.CONTRACT_MASTER_SYNC_ENV, "0")
    # daily_maintenance 默认把 marker 写到生产 DATA_ROOT；单测必须重定向到 tmp，
    # 否则会写入 backend/data/universe/maintenance_finalized.json 测试交易日污染。
    real_write_marker = maintenance.write_maintenance_marker
    marker_path = tmp_path / "universe" / "maintenance_finalized.json"

    def _write_tmp_marker(trading_day: Any, **kwargs: Any) -> Path:
        kwargs["path"] = kwargs.get("path") or marker_path
        return real_write_marker(trading_day, **kwargs)

    monkeypatch.setattr(maintenance, "write_maintenance_marker", _write_tmp_marker)
    monkeypatch.setattr(maintenance, "_check_last_bar_integrity", lambda *_a, **_k: [])
    # 可追溯性门禁默认不扫描真实 data/bars：品种列表置空即快速通过；
    # 语义/失败分支由 TestTraceabilityGate 注入 loader 直接测。
    monkeypatch.setattr(maintenance, "known_symbols", lambda: [])
    # 不读真实 Redis（生产 dirty key 可能真实存在）：默认视为无待修复品种；
    # repair 语义由 TestDerivedDirtyRepair 注入 reader/runner 直接测。
    monkeypatch.setattr(maintenance.derived_repair, "read_dirty_entries", lambda *_a, **_k: [])
    # repair_symbols 默认会建 Redis 连接取 per-symbol 锁：测试用最小替身。
    monkeypatch.setattr(maintenance.derived_repair, "_redis_connection", lambda: FakeLockRedis())
