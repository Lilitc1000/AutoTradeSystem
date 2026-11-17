"""bwrap 沙箱：单实例 worker 的命令构造、资源限制与子进程协议。

B8-C3 起同一套边界同时服务旧 ``strategy_worker`` 与 CODE 的
``live_sandbox_worker``（请求/响应由 ``SandboxProcess.request`` 承载）。

安全边界（M4-F-2）：
- 独立 PID/网络/IPC/UTS 命名空间，无网络；
- 清空环境变量，仅注入 PYTHONPATH/PATH/HOME/TMPDIR 与 TZ；不传 DB/Redis/CTP 凭证；
- 只读挂载源码与 /usr，/tmp 为 tmpfs；用户代码通过 stdin 送入，不落盘；
- 以容器内 uid 1000 运行、drop capabilities；
- rlimit + 父进程 watchdog 限制 CPU/内存/进程数/单事件超时；
- bwrap 不可用或启动失败时抛 SandboxUnavailable，调用方 fail-closed。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import resource
import shutil
import sys
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SANDBOX_UID = 1000
SANDBOX_GID = 1000
# F-54：bwrap --clearenv 会丢掉容器 TZ，使沙箱内 datetime.now() 回退 UTC，
# 父进程/DB 却按 Asia/Shanghai 解释，日志与过期判断早 8 小时。沙箱必须显式
# 继承容器时区约定（AGENTS 硬性约定 #1），不做任何 +8 偏移。
SANDBOX_TZ = "Asia/Shanghai"
SANDBOX_SOURCE = Path(__file__).resolve().parent.parent
SANDBOX_DATA = SANDBOX_SOURCE.parent / "data"


class SandboxError(RuntimeError):
    """沙箱子进程异常/退出/协议损坏。"""


class SandboxUnavailable(SandboxError):
    """bwrap 不可用或不具备创建命名空间权限。"""


@dataclass(frozen=True)
class SandboxLimits:
    cpu_seconds: int = 1800
    memory_mb: int = 512
    processes: int = 64
    open_files: int = 128
    file_size_mb: int = 32


def _limit(resource_id: int, soft: int, hard: int | None = None) -> None:
    with contextlib.suppress(ValueError, OSError):
        resource.setrlimit(resource_id, (soft, hard if hard is not None else soft))


def sandbox_preexec(limits: SandboxLimits) -> Callable[[], None]:
    """在 exec bwrap 前设置 rlimit；bwrap 及其 worker 继承。"""

    def apply() -> None:
        _limit(resource.RLIMIT_CPU, limits.cpu_seconds, limits.cpu_seconds + 1)
        _limit(resource.RLIMIT_AS, limits.memory_mb * 1024 * 1024)
        _limit(resource.RLIMIT_NPROC, limits.processes)
        _limit(resource.RLIMIT_NOFILE, limits.open_files)
        _limit(resource.RLIMIT_FSIZE, limits.file_size_mb * 1024 * 1024)
        _limit(resource.RLIMIT_CORE, 0)

    return apply


def build_sandbox_command(
    *,
    python: str | None = None,
    worker_module: str = "futures_trading.processes.strategy_worker",
    data_dir: Path | None = None,
) -> list[str]:
    """构造 bwrap argv；若镜像无 bwrap 由调用方转 SandboxUnavailable。"""
    bwrap = shutil.which("bwrap") or "/usr/bin/bwrap"
    if not Path(bwrap).exists():
        raise SandboxUnavailable("bwrap 不存在，拒绝直接执行用户策略")
    source = SANDBOX_SOURCE
    if not source.exists():
        raise SandboxUnavailable(f"沙箱源码目录不存在：{source}")
    py = python or sys.executable
    # /usr/share/zoneinfo 已随 /usr 只读挂载；再挂 /etc/localtime 作为镜像
    # 时区配置的兜底，避免 TZ 数据库缺失时回退 UTC。
    localtime = Path("/etc/localtime")
    localtime_bind = (
        ["--ro-bind", str(localtime), "/etc/localtime"] if localtime.exists() else []
    )
    argv = [
        bwrap,
        "--die-with-parent",
        "--new-session",
        "--unshare-all",
        "--unshare-net",
        "--clearenv",
        *localtime_bind,
        "--ro-bind",
        "/usr",
        "/usr",
        "--ro-bind",
        "/lib",
        "/lib",
        "--ro-bind",
        "/lib64",
        "/lib64",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--tmpfs",
        "/tmp",
        "--dir",
        "/app",
        "--ro-bind",
        str(source),
        "/app/src",
        *(["--ro-bind", str(data_dir), "/app/data"] if data_dir is not None else []),
        "--chdir",
        "/app",
        "--uid",
        str(SANDBOX_UID),
        "--gid",
        str(SANDBOX_GID),
        "--cap-drop",
        "ALL",
        "--setenv",
        "PATH",
        "/usr/local/bin:/usr/bin:/bin",
        "--setenv",
        "PYTHONPATH",
        "/app/src",
        "--setenv",
        "TZ",
        SANDBOX_TZ,
        "--setenv",
        "PYTHONUNBUFFERED",
        "1",
        "--setenv",
        "HOME",
        "/tmp",
        "--setenv",
        "TMPDIR",
        "/tmp",
        "--setenv",
        "OPENBLAS_NUM_THREADS",
        "1",
        "--setenv",
        "OMP_NUM_THREADS",
        "1",
        "--setenv",
        "MKL_NUM_THREADS",
        "1",
        py,
        "-m",
        worker_module,
    ]
    return argv


class SandboxProcess:
    """单实例 worker 子进程；stdin/stdout 传 JSONL，stderr 仅保留诊断。"""

    def __init__(
        self,
        *,
        instance_id: str,
        limits: SandboxLimits | None = None,
        event_timeout_seconds: float = 20.0,
        worker_module: str = "futures_trading.processes.strategy_worker",
        data_dir: Path | None = None,
    ) -> None:
        self.instance_id = instance_id
        self.limits = limits or SandboxLimits()
        self.event_timeout_seconds = event_timeout_seconds
        self.worker_module = worker_module
        self.data_dir = data_dir
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._stderr_tail: deque[str] = deque(maxlen=40)
        self._write_lock = asyncio.Lock()
        self._pending_since: float | None = None
        self._last_activity = time.monotonic()
        self._closed = False
        self._queue: asyncio.Queue[dict[str, Any] | Exception | None] = asyncio.Queue()

    async def start(self, init_payload: dict[str, Any]) -> None:
        argv = build_sandbox_command(
            worker_module=self.worker_module, data_dir=self.data_dir
        )
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=2**20,
                preexec_fn=sandbox_preexec(self.limits),
            )
        except (OSError, PermissionError) as exc:
            raise SandboxUnavailable(f"启动沙箱失败：{exc}") from exc
        self._stderr_task = asyncio.create_task(self._drain_stderr(), name=f"stderr-{self.instance_id}")
        self._reader_task = asyncio.create_task(self._read_stdout(), name=f"stdout-{self.instance_id}")
        await self.send({"type": "init", **init_payload})

    async def send(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise SandboxError("沙箱未启动")
        line = json.dumps(payload, ensure_ascii=False, default=str) + "\n"
        async with self._write_lock:
            proc.stdin.write(line.encode("utf-8"))
            await proc.stdin.drain()
        if payload.get("type") in {"init", "bar", "fill"}:
            self._pending_since = time.monotonic()

    async def messages(self) -> AsyncIterator[dict[str, Any]]:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            if isinstance(item, Exception):
                raise item
            yield item

    async def next_message(self, *, timeout: float | None = None) -> dict[str, Any]:
        """读取下一条 worker 消息（B8-C3 CODE 请求/响应）。"""
        try:
            item = await asyncio.wait_for(self._queue.get(), timeout)
        except TimeoutError as exc:
            raise SandboxError(
                f"策略实例 {self.instance_id} 等待 worker 响应超时"
                f"（{timeout:.0f}s）" if timeout is not None else "等待 worker 响应超时"
            ) from exc
        if item is None:
            raise SandboxError(f"策略实例 {self.instance_id} 沙箱已关闭")
        if isinstance(item, Exception):
            raise item
        return item

    async def request(self, payload: dict[str, Any]) -> dict[str, Any]:
        """发送一条协议消息并等待下一条响应（单消费者，CODE worker 专用）。"""
        await self.send(payload)
        return await self.next_message()

    def ensure_healthy(self) -> None:
        if self._pending_since is None:
            return
        elapsed = time.monotonic() - max(self._pending_since, self._last_activity)
        if elapsed > self.event_timeout_seconds:
            raise SandboxError(
                f"策略实例 {self.instance_id} 单事件超时 {self.event_timeout_seconds:.0f}s，已终止沙箱"
            )

    async def stop(self, *, timeout: float = 5.0) -> None:
        if self._proc is None or self._closed:
            return
        self._closed = True
        with contextlib.suppress(Exception):
            await self.send({"type": "stop"})
            await asyncio.wait_for(self._proc.wait(), timeout=timeout)
        if self._proc.returncode is None:
            self._proc.terminate()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._proc.wait(), timeout=3)
        if self._proc.returncode is None:
            self._proc.kill()
            with contextlib.suppress(Exception):
                await self._proc.wait()
        await self._cleanup_tasks()

    async def close(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            self._proc.terminate()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._proc.wait(), timeout=3)
        if self._proc is not None and self._proc.returncode is None:
            self._proc.kill()
            with contextlib.suppress(Exception):
                await self._proc.wait()
        await self._cleanup_tasks()

    async def _read_stdout(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            while line := await self._proc.stdout.readline():
                try:
                    payload = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise SandboxError(f"沙箱协议损坏：{line[:200]!r}") from exc
                if not isinstance(payload, dict):
                    raise SandboxError("沙箱协议消息不是对象")
                self._last_activity = time.monotonic()
                self._pending_since = None
                await self._queue.put(payload)
            code = await self._proc.wait()
            if code == 0 and self._closed:
                return
            detail = " | ".join(self._stderr_tail)[-2000:]
            raise SandboxError(f"沙箱 worker 退出（code={code}）：{detail}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 传给 supervisor
            await self._queue.put(exc)
        finally:
            await self._queue.put(None)

    async def _drain_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        try:
            while line := await self._proc.stderr.readline():
                text = line.decode("utf-8", "replace").rstrip()
                if text:
                    self._stderr_tail.append(text)
                    logger.warning("[sandbox:%s] %s", self.instance_id, text)
        except asyncio.CancelledError:
            raise

    async def _cleanup_tasks(self) -> None:
        for task in (self._reader_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
        for task in (self._reader_task, self._stderr_task):
            if task is not None:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task


__all__ = [
    "SANDBOX_DATA",
    "SANDBOX_GID",
    "SANDBOX_TZ",
    "SANDBOX_UID",
    "SandboxError",
    "SandboxLimits",
    "SandboxProcess",
    "SandboxUnavailable",
    "build_sandbox_command",
    "sandbox_preexec",
]
