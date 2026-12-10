"""扫描沙箱读循环：无输出时也能按 deadline/cancel 及时中止（INV-SCAN-03）。"""

from __future__ import annotations

import subprocess
import sys
import threading
from time import monotonic

import pytest

from futures_trading.trading.application.strategy.backtest.scan_sandbox import (
    ScanExecutionCancelled,
    ScanExecutionTimeout,
    iter_sandbox_messages,
)


def _sleeping_proc() -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(5)"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )


def _finish(proc: subprocess.Popen[bytes]) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def test_iter_messages_times_out_without_output() -> None:
    proc = _sleeping_proc()
    try:
        with pytest.raises(ScanExecutionTimeout):
            list(
                iter_sandbox_messages(
                    proc, deadline=monotonic() + 0.2, cancel_event=None
                )
            )
    finally:
        _finish(proc)


def test_iter_messages_cancels_on_event() -> None:
    proc = _sleeping_proc()
    cancel = threading.Event()
    cancel.set()
    try:
        with pytest.raises(ScanExecutionCancelled):
            list(iter_sandbox_messages(proc, deadline=None, cancel_event=cancel))
    finally:
        _finish(proc)


def test_iter_messages_reads_jsonl_until_eof() -> None:
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; sys.stdout.write('{\"type\": \"scan_result\"}\\n'); sys.stdout.flush()",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    try:
        messages = list(
            iter_sandbox_messages(proc, deadline=None, cancel_event=None)
        )
    finally:
        _finish(proc)
    assert messages == [{"type": "scan_result"}]
