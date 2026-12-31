"""ProcessBase 测试（无 db 依赖）。

心跳用 FakeRedis 验证 key 格式与 TTL；优雅退出验证 stop event。
"""

from __future__ import annotations

import asyncio
from datetime import datetime

import pytest

from futures_trading.common.settings import settings
from futures_trading.processes.base import HEARTBEAT_TTL_SECONDS, ProcessBase
from tests.support.patching import replace_attr


class FakeRedis:
    """最小 async redis 替身：记录 set 调用。"""

    def __init__(self) -> None:
        self.store: dict[str, tuple[str, int | None]] = {}

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.store[key] = (value, ex)

    async def delete(self, key: str) -> None:
        self.store.pop(key, None)

    async def aclose(self) -> None:
        pass


class _StubProcess(ProcessBase):
    name = "stub"
    deps_ok = True

    def __init__(self) -> None:
        super().__init__()
        self.fake = FakeRedis()

    async def _run(self) -> None:
        await self._stop.wait()

    async def _heartbeat_dependencies_ok(self) -> bool:
        return self.deps_ok

    async def start(self) -> None:  # 跳过真实 redis 与信号注册
        replace_attr(self, "_redis", self.fake)
        await asyncio.gather(self._run(), self._heartbeat_loop())
        await self._cleanup()


@pytest.mark.asyncio
async def test_heartbeat_key_and_ttl() -> None:
    import signal as signal_mod

    process = _StubProcess()
    task = asyncio.create_task(process.start())
    await asyncio.sleep(0.1)  # 等第一轮心跳
    process._request_stop(signal_mod.SIGTERM)
    await asyncio.wait_for(task, timeout=2)

    key = f"{settings.redis_key_prefix}:proc:stub:hb"
    assert key in process.fake.store
    value, ttl = process.fake.store[key]
    assert ttl == HEARTBEAT_TTL_SECONDS
    datetime.fromisoformat(value)  # 可解析为 ISO 时间


@pytest.mark.asyncio
async def test_graceful_stop_sets_event() -> None:
    import signal as signal_mod

    process = _StubProcess()
    task = asyncio.create_task(process.start())
    await asyncio.sleep(0.05)
    process._request_stop(signal_mod.SIGTERM)
    await asyncio.wait_for(task, timeout=2)
    assert process.stopped


@pytest.mark.asyncio
async def test_heartbeat_removed_when_dependency_unavailable() -> None:
    """关键依赖不可用时不写心跳并清理旧 key，healthz 才能及时降级。"""
    import signal as signal_mod

    process = _StubProcess()
    process.deps_ok = False
    key = f"{settings.redis_key_prefix}:proc:stub:hb"
    process.fake.store[key] = ("stale", HEARTBEAT_TTL_SECONDS)
    task = asyncio.create_task(process.start())
    await asyncio.sleep(0.1)
    process._request_stop(signal_mod.SIGTERM)
    await asyncio.wait_for(task, timeout=2)

    assert key not in process.fake.store
