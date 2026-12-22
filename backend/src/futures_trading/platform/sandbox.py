"""bwrap 沙箱：单实例 worker 的命令构造、资源限制与子进程协议。

只服务 IR/CODE 的 ``live_sandbox_worker`` 与回测/扫描的
``backtest_sandbox_worker``（请求/响应由 ``SandboxProcess.request`` 承载）；
worker 模块必须显式传入，无默认 worker。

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
import functools
import json
import logging
import os
import resource
import shutil
import subprocess
import sys
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..common.beijing_time import CST

logger = logging.getLogger(__name__)

SANDBOX_UID = 1000
SANDBOX_GID = 1000
# F-54：bwrap --clearenv 会丢掉容器 TZ，使沙箱内 datetime.now() 回退 UTC，
# 父进程/DB 却按 Asia/Shanghai 解释，日志与过期判断早 8 小时。沙箱必须显式
# 继承容器时区约定（AGENTS 硬性约定 #1），不做任何 +8 偏移。
SANDBOX_TZ = CST.key
# 平台层在 ``futures_trading/platform/`` 下：sandbox.py -> platform -> futures_trading -> src，
# 沙箱只读挂载 backend/src，保证 worker 可 import futures_trading。
SANDBOX_SOURCE = Path(__file__).resolve().parent.parent.parent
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


# RLIMIT_NPROC 的**实测下限**：内核按「该 uid 在宿主侧的全部进程」计数，容器内既看不到
# 也控制不了——同一容器里只有 8 个进程时，`ulimit -u 400` 仍让 bwrap 创建命名空间 EAGAIN，
# 500 才通过（宿主侧该 uid 约 450 个进程）。因此任何小于宿主负载的绝对上限都会让沙箱起不来。
_NPROC_FLOOR = 4096


@functools.lru_cache(maxsize=1)
def _probe_nproc_floor() -> int:
    """探测本宿主真实可用的 RLIMIT_NPROC 下限（≥ _NPROC_FLOOR）。

    内核按「该 uid 在宿主侧的全部进程数」判定，容器内既读不到也控制不了——实测容器只有
    8 个进程时 `ulimit -u 400` 仍让 bwrap 创建命名空间 EAGAIN、500 才通过。因此固定值
    换台宿主就可能失效；这里用子进程试探（设上限后 fork 是否成功），结果按进程缓存，
    只付一次代价。探测全部失败时退回 65536（等价于不设实际约束，保证沙箱可用）。
    """
    template = [
        "import os, resource, sys",
        "limit = {limit}",
        "resource.setrlimit(resource.RLIMIT_NPROC, (limit, limit))",
        "try:",
        "    os.fork()",
        "except OSError:",
        "    sys.exit(3)",
        "sys.exit(0)",
    ]
    for candidate in (4096, 8192, 16384, 32768, 65536):
        code = chr(10).join(template).format(limit=candidate)
        try:
            result = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=30, check=False)
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode == 0:
            return candidate
    return 65536


def _ambient_process_count() -> int:
    """容器内当前进程总数（仅作参考，不是 RLIMIT_NPROC 的真实基数）。

    RLIMIT_NPROC 是**绝对**上限，而内核计数器是宿主侧该 uid 的进程总数——容器内观测不到。
    实测：容器 947 进程时 `ulimit -u 400` 连普通 `fork()` 都 EAGAIN；容器只有 8 进程时
    `ulimit -u 400` 依然 EAGAIN、500 才通过。故上限取「当前用量 + 允许新增」并加一个
    经验下限，避免宿主机一忙沙箱就整体不可用。
    """
    try:
        return sum(1 for name in os.listdir("/proc") if name.isdigit())
    except OSError:
        return 0


def sandbox_preexec(limits: SandboxLimits) -> Callable[[], None]:
    """在 exec bwrap 前设置 rlimit；bwrap 及其 worker 继承。"""

    def apply() -> None:
        _limit(resource.RLIMIT_CPU, limits.cpu_seconds, limits.cpu_seconds + 1)
        _limit(resource.RLIMIT_AS, limits.memory_mb * 1024 * 1024)
        _limit(
            resource.RLIMIT_NPROC,
            max(_ambient_process_count(), _NPROC_FLOOR, _probe_nproc_floor()) + limits.processes,
        )
        _limit(resource.RLIMIT_NOFILE, limits.open_files)
        _limit(resource.RLIMIT_FSIZE, limits.file_size_mb * 1024 * 1024)
        _limit(resource.RLIMIT_CORE, 0)

    return apply


def _python_runtime_prefixes(python: str) -> list[Path]:
    """返回 interpreter 需要只读挂载的隔离运行时前缀（如 GitHub Actions /opt）。

    /usr、/lib、/lib64 已由 bwrap 只读挂载；setup-python 等环境把 Python 装在
    /opt/hostedtoolcache 下，不额外挂载会导致 bwrap execvp 找不到解释器。
    仅挂载 executable 自身所属 prefix（含真实路径），不扩大宿主机可见范围。
    """
    prefixes: list[Path] = []
    exe = Path(python)
    candidates = [exe]
    with contextlib.suppress(OSError):
        candidates.append(exe.resolve())
    for candidate in candidates:
        if candidate.parent.name != "bin":
            continue
        prefix = candidate.parent.parent
        if not prefix.is_absolute() or not prefix.exists() or prefix == Path("/"):
            continue
        if any(prefix == root or root in prefix.parents for root in (Path("/usr"), Path("/lib"), Path("/lib64"))):
            continue
        if prefix not in prefixes:
            prefixes.append(prefix)
    return prefixes


def build_sandbox_command(
    *,
    python: str | None = None,
    worker_module: str,
    data_dir: Path | None = None,
) -> list[str]:
    """构造 bwrap argv；``worker_module`` 必须显式指定（不允许回退旧 worker）。"""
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
    localtime_bind = ["--ro-bind", str(localtime), "/etc/localtime"] if localtime.exists() else []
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
        *[item for prefix in _python_runtime_prefixes(py) for item in ("--ro-bind", str(prefix), str(prefix))],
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
        worker_module: str,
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
        argv = build_sandbox_command(worker_module=self.worker_module, data_dir=self.data_dir)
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
        """读取下一条 worker 消息（CODE 请求/响应）。"""
        try:
            item = await asyncio.wait_for(self._queue.get(), timeout)
        except TimeoutError as exc:
            raise SandboxError(
                f"策略实例 {self.instance_id} 等待 worker 响应超时（{timeout:.0f}s）"
                if timeout is not None
                else "等待 worker 响应超时"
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
            raise SandboxError(f"策略实例 {self.instance_id} 单事件超时 {self.event_timeout_seconds:.0f}s，已终止沙箱")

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
