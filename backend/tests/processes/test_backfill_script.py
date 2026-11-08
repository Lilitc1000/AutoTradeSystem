"""backfill 脚本测试（F-81）：子进程 cwd 与失败退出码。

不访问真实数据目录：缺口检测与批次排序均 mock；subprocess 用 fake 记录调用。
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.data import backfill


def _fake_run(
    returncode: int = 0,
    stdout: str = "[完成] ExHq 写入 2 个组合，未取到 0 个",
    stderr: str = "",
) -> tuple[Callable[..., SimpleNamespace], list[tuple[list[str], dict[str, Any]]]]:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append((cmd, kwargs))
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    return run, calls


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """隔离文件系统：固定 2 个品种缺口，不读真实 parquet；主参数走 main()。"""
    monkeypatch.setattr(backfill, "find_gaps", lambda: {"1m": ["rb", "au"]})
    monkeypatch.setattr(backfill, "_majority_first", lambda syms: list(syms))
    monkeypatch.setattr(sys, "argv", ["backfill.py"])


class TestBackfillSubprocess:
    def test_runs_from_backend_root_not_scripts_dir(self, monkeypatch: pytest.MonkeyPatch) -> None:
        run, calls = _fake_run()
        monkeypatch.setattr(backfill.subprocess, "run", run)

        assert backfill.main() == 0
        assert len(calls) == 1
        cmd, kwargs = calls[0]
        # 命令本身是相对 backend 的 scripts/data/...，cwd 必须也是 backend 根。
        # 断言目录名与包结构，而不是与测试里同一表达式算出的 BACKEND_ROOT 互证。
        assert cmd[1] == "scripts/data/fetch_exhq.py"
        assert kwargs["cwd"].name == "backend"
        assert (kwargs["cwd"] / "src" / "futures_trading").is_dir()

    def test_batch_failure_exits_nonzero_and_keeps_stats(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        run, _ = _fake_run(returncode=1, stdout="[完成] ExHq 写入 2 个组合，未取到 1 个")
        monkeypatch.setattr(backfill.subprocess, "run", run)

        assert backfill.main() == 1
        out = capsys.readouterr().out
        # 统计仍要保留（写入/未取到），失败批次单独可见
        assert "完成：写入 2，未取到 1" in out
        assert "失败批次 1 个" in out

    def test_timeout_marks_failed_batch_and_continues(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """单批 subprocess 超时只记失败，不能中止后续批次（F-81）。"""
        # 31 个品种 → 30 + 1 两个批次
        monkeypatch.setattr(backfill, "find_gaps", lambda: {"1m": [f"s{i}" for i in range(31)]})
        calls: list[list[str]] = []

        def run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
            calls.append(cmd)
            if len(calls) == 1:
                raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))
            return SimpleNamespace(
                returncode=0, stdout="[完成] ExHq 写入 1 个组合，未取到 0 个", stderr=""
            )

        monkeypatch.setattr(backfill.subprocess, "run", run)

        assert backfill.main() == 1
        out = capsys.readouterr().out
        assert len(calls) == 2  # 第一批超时后仍在跑第二批
        assert "超时" in out
        assert "失败批次 1 个" in out

    def test_all_batches_ok_exits_zero(self, monkeypatch: pytest.MonkeyPatch) -> None:
        run, _ = _fake_run(returncode=0)
        monkeypatch.setattr(backfill.subprocess, "run", run)

        assert backfill.main() == 0
