"""扫描沙箱子进程的 JSONL 读取与超时/取消钩子。

从 ``scan.run_sandboxed_scan`` 拆出，原因：父进程必须能在**无输出**时检查
worker 执行超时与优雅退出信号；``for line in proc.stdout`` 会阻塞 readline，
无法及时 terminate 子进程。这里用 select+os.read 逐块读取。

只做进程 IO 与协议解码，不依赖 DB/Redis；API 进程不传 deadline/cancel
（保持原有阻塞语义），仅 backtest_worker 使用。
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import threading
from collections.abc import Iterator
from time import monotonic
from typing import Any

from .....common.errors import ValidationError

_READ_CHUNK_BYTES = 65536
_READ_POLL_SECONDS = 0.5


class ScanExecutionTimeout(Exception):
    """沙箱扫描超过 worker 执行预算，父进程已终止子进程。"""


class ScanExecutionCancelled(Exception):
    """worker 优雅退出时中止在途扫描。"""


def iter_sandbox_messages(
    proc: subprocess.Popen[bytes],
    *,
    deadline: float | None,
    cancel_event: threading.Event | None,
) -> Iterator[dict[str, Any]]:
    """逐条读取沙箱 stdout JSONL；超时/取消立即抛异常（调用方负责 terminate）。"""
    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    buffer = b""
    watch = deadline is not None or cancel_event is not None
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise ScanExecutionCancelled("扫描被 worker 停止")
        if deadline is not None and monotonic() >= deadline:
            raise ScanExecutionTimeout("扫描执行超过预算，已终止沙箱")
        ready, _, _ = select.select(
            [fd], [], [], _READ_POLL_SECONDS if watch else None
        )
        if not ready:
            continue
        chunk = os.read(fd, _READ_CHUNK_BYTES)
        if not chunk:
            break
        buffer += chunk
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            message = decode_sandbox_message(line)
            if message is not None:
                yield message
    if buffer.strip():
        message = decode_sandbox_message(buffer)
        if message is not None:
            yield message


def decode_sandbox_message(line: bytes) -> dict[str, Any] | None:
    if not line.strip():
        return None
    try:
        message = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationError(f"扫描沙箱协议损坏：{line[:200]!r}") from exc
    if not isinstance(message, dict):
        raise ValidationError("扫描沙箱协议消息不是对象")
    return message


__all__ = [
    "ScanExecutionCancelled",
    "ScanExecutionTimeout",
    "decode_sandbox_message",
    "iter_sandbox_messages",
]
