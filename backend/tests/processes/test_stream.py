"""SSE 频道前缀契约测试（F-78 / INV-78-1..4）。

覆盖逻辑频道名→物理 Redis 频道映射、白名单、空前缀/非法前缀 fail-closed、
回包 `channel` 还原为逻辑名；真实 Redis 不可用时集成用例跳过（BLOCKED）。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncGenerator
from typing import Any, cast

import pytest
from fastapi import HTTPException

from futures_trading.common.settings import settings
from futures_trading.trading.router import stream as stream_module

pytestmark = pytest.mark.asyncio


class _FakePubsub:
    def __init__(self, messages: list[dict[str, Any]] | None = None) -> None:
        self.subscribed: tuple[str, ...] = ()
        self._messages = list(messages or [])

    async def subscribe(self, *channels: str) -> None:
        self.subscribed = channels

    async def get_message(self, **_kwargs: Any) -> dict[str, Any] | None:
        if self._messages:
            return self._messages.pop(0)
        return None

    async def unsubscribe(self) -> None:
        return None


class _FakeRedis:
    def __init__(self, pubsub: _FakePubsub) -> None:
        self.pubsub_instance = pubsub
        self.closed = False

    def pubsub(self) -> _FakePubsub:
        return self.pubsub_instance

    async def close(self) -> None:
        self.closed = True

    async def aclose(self) -> None:
        self.closed = True


def _install_fake_redis(
    monkeypatch: pytest.MonkeyPatch, messages: list[dict[str, Any]] | None = None
) -> _FakeRedis:
    fake = _FakeRedis(_FakePubsub(messages))
    monkeypatch.setattr(stream_module.redis, "from_url", lambda *_a, **_k: fake)
    return fake


async def _prime_stream(response: Any) -> str:
    """驱动一次生成器以触发订阅，然后关闭（无消息时产出 keepalive 注释行）。"""
    line = await response.body_iterator.__anext__()
    await response.body_iterator.aclose()
    return str(line)


async def _first_event(response: Any) -> dict[str, Any]:
    line = await response.body_iterator.__anext__()
    await response.body_iterator.aclose()
    return dict(json.loads(str(line).removeprefix("data: ").strip()))


async def test_logical_channels_map_to_prefixed_physical(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """逻辑名订阅侧映射为 `{prefix}:{logical}`，白名单仍作用于逻辑名。"""
    fake = _install_fake_redis(monkeypatch)
    response = await stream_module.stream(channels="md.tick.rb,signal.outcome")
    assert await _prime_stream(response) == ": keepalive\n\n"
    assert fake.pubsub_instance.subscribed == (
        f"{settings.redis_key_prefix}:md.tick.rb",
        f"{settings.redis_key_prefix}:signal.outcome",
    )
    assert fake.closed is True


async def test_prefix_is_configurable(monkeypatch: pytest.MonkeyPatch) -> None:
    """物理前缀跟随配置，回包仍只暴露逻辑名。"""
    monkeypatch.setattr(settings, "redis_key_prefix", "test")
    fake = _install_fake_redis(
        monkeypatch,
        [{"type": "message", "channel": "test:md.tick.rb", "data": '{"symbol": "rb", "last": "1"}'}],
    )
    response = await stream_module.stream(channels="md.tick.rb")
    event = await _first_event(response)
    assert fake.pubsub_instance.subscribed == ("test:md.tick.rb",)
    assert event["channel"] == "md.tick.rb"
    assert event["payload"] == {"symbol": "rb", "last": "1"}


async def test_response_channel_is_logical_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """回包物理名剥离前缀后还原为逻辑名（前端契约不变）。"""
    _install_fake_redis(
        monkeypatch,
        [
            {
                "type": "message",
                "channel": f"{settings.redis_key_prefix}:trade.fill",
                "data": '{"order_id": "o-1"}',
            }
        ],
    )
    response = await stream_module.stream(channels="trade.fill")
    event = await _first_event(response)
    assert event["channel"] == "trade.fill"


async def test_drops_message_outside_prefix_domain(monkeypatch: pytest.MonkeyPatch) -> None:
    """前缀域外消息（配置不一致/绕过总线）丢弃，不转发给前端。"""
    _install_fake_redis(
        monkeypatch,
        [
            {"type": "message", "channel": "other:md.tick.rb", "data": '{"symbol": "rb"}'},
            {
                "type": "message",
                "channel": f"{settings.redis_key_prefix}:md.tick.rb",
                "data": '{"symbol": "rb"}',
            },
        ],
    )
    response = await stream_module.stream(channels="md.tick.rb")
    event = await _first_event(response)
    assert event["channel"] == "md.tick.rb"


async def test_drops_in_domain_message_outside_whitelist(monkeypatch: pytest.MonkeyPatch) -> None:
    """前缀域内但白名单外的消息（如内部维护频道）丢弃，不转发给前端。"""
    _install_fake_redis(
        monkeypatch,
        [
            {
                "type": "message",
                "channel": f"{settings.redis_key_prefix}:maintenance:control",
                "data": '{"action": "pause"}',
            },
            {
                "type": "message",
                "channel": f"{settings.redis_key_prefix}:md.tick.rb",
                "data": '{"symbol": "rb"}',
            },
        ],
    )
    response = await stream_module.stream(channels="md.tick.rb")
    event = await _first_event(response)
    assert event["channel"] == "md.tick.rb"


@pytest.mark.parametrize(
    "channel",
    ["trade.order", "trade.order.cancel", "trade.account", "maintenance:control", "internal.secret"],
)
async def test_whitelist_rejects_internal_channels(channel: str) -> None:
    """未登记逻辑频道一律 400（fail-closed）。"""
    with pytest.raises(HTTPException) as exc:
        await stream_module.stream(channels=channel)
    assert exc.value.status_code == 400


async def test_whitelist_rejects_physical_channel_name() -> None:
    """前端只能传逻辑名；带物理前缀的请求 400。"""
    with pytest.raises(HTTPException) as exc:
        await stream_module.stream(channels=f"{settings.redis_key_prefix}:md.tick.rb")
    assert exc.value.status_code == 400


@pytest.mark.parametrize("prefix", ["", "bad:prefix", "bad prefix", "bad*prefix", "bad/prefix"])
async def test_invalid_prefix_fail_closed(monkeypatch: pytest.MonkeyPatch, prefix: str) -> None:
    """空前缀/非法前缀拒绝订阅，绝不回退到裸频道（不创建 Redis 连接）。"""
    monkeypatch.setattr(settings, "redis_key_prefix", prefix)

    def _unexpected_redis(*_a: Any, **_k: Any) -> None:
        raise AssertionError("非法前缀不得创建 Redis 连接")

    monkeypatch.setattr(stream_module.redis, "from_url", _unexpected_redis)
    with pytest.raises(HTTPException) as exc:
        await stream_module.stream(channels="md.tick.rb")
    assert exc.value.status_code == 500


async def test_real_redis_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    """真实 Redis 集成：发布物理频道，SSE 回包逻辑频道；无 Redis 时跳过（BLOCKED）。"""
    import redis.asyncio as redis

    probe = redis.from_url(settings.redis_url, decode_responses=True)
    try:
        await probe.ping()
    except Exception as exc:  # noqa: BLE001 - 外部依赖不可得，记为 BLOCKED 跳过
        await probe.aclose()
        pytest.skip(f"BLOCKED: Redis 不可用（{type(exc).__name__}）")

    prefix = f"atstest{uuid.uuid4().hex[:8]}"
    physical = f"{prefix}:md.tick.rb"
    monkeypatch.setattr(settings, "redis_key_prefix", prefix)
    response = await stream_module.stream(channels="md.tick.rb")
    iterator = cast(AsyncGenerator[str, None], response.body_iterator)

    async def _next_data_event() -> str:
        while True:
            raw = await iterator.__anext__()
            if str(raw).startswith("data: "):
                return str(raw)

    first = asyncio.create_task(_next_data_event())
    try:
        for _ in range(100):
            counts = await probe.pubsub_numsub(physical)
            if counts and counts[0][1] > 0:
                break
            await asyncio.sleep(0.02)
        await probe.publish(physical, '{"symbol": "rb", "last": "1"}')
        line = await asyncio.wait_for(first, timeout=5)
        event = json.loads(line.removeprefix("data: ").strip())
        assert event["channel"] == "md.tick.rb"
        assert event["payload"] == {"symbol": "rb", "last": "1"}
    finally:
        await iterator.aclose()
        await probe.aclose()
