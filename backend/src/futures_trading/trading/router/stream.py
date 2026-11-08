"""实时流 API（M3-a）：SSE 转发 Redis 频道。

为什么 SSE 而非 WebSocket：全部数据流都是服务端→前端单向（行情/信号/
回报/心跳）；SSE 是浏览器原生（断线自动重连、事件源语义），比 WS 少
一半复杂度。前端干预走 REST POST，不需要双向通道。

F-78 频道契约：对外只使用**逻辑频道名**（如 `md.tick.rb`），物理 Redis
频道由 `{settings.redis_key_prefix}:{逻辑名}` 构造（与 `MessageBus.channel`
同规则）。订阅时映射为物理名，回包 `channel` 再还原为逻辑名，前端零改动。

安全：channels 白名单前缀校验（作用于逻辑名）——防止订阅任意内部频道；
越权过滤（频道级 owner/account）依赖 F-11，本端点只保证能收到已登记频道，
不保证只收到当前用户的账号数据。
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import AsyncIterator

import redis.asyncio as redis
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse

from ...common.settings import settings
from ..infrastructure.messaging.bus import MessageBus

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/stream", tags=["stream"])

# 允许订阅的频道前缀（与 message_bus 协议对应；只匹配逻辑名）
_ALLOWED_PREFIXES = (
    "md.bar.",
    "md.tick.",
    "signal.outcome",
    "trade.fill",
    "trade.order.status",  # M3-e2 执行结果回报（手动/自动单追踪）
)

# Redis 频道前缀只允许字母/数字/下划线/点/连字符；含空白、冒号或通配符即视为配置非法
_PREFIX_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+$")

# 心跳保活间隔（秒）——SSE 经代理时需要定期注释行防断开
_KEEPALIVE_SECONDS = 15


def _validate_channels(channels: list[str]) -> list[str]:
    for channel in channels:
        if not channel or not channel.startswith(_ALLOWED_PREFIXES):
            raise HTTPException(status_code=400, detail=f"不允许订阅的频道: {channel}")
    return channels


def _validated_prefix() -> str:
    """读取并校验 Redis 前缀；空/非法时 fail-closed，绝不回退到裸频道。"""
    prefix = settings.redis_key_prefix
    if not prefix or not _PREFIX_PATTERN.fullmatch(prefix):
        logger.error("redis_key_prefix 非法，拒绝 SSE 订阅: %r", prefix)
        raise HTTPException(status_code=500, detail="实时流频道前缀配置非法")
    return prefix


@router.get("")
async def stream(channels: str = Query(description="逗号分隔频道，如 signal.outcome,trade.fill")) -> StreamingResponse:
    """SSE 端点：订阅指定频道，实时转发消息。

    事件格式（与 Redis payload 同构）:
        data: {"channel": "signal.outcome", "payload": {...}}
    """
    requested = [c.strip() for c in channels.split(",") if c.strip()]
    if not requested:
        raise HTTPException(status_code=400, detail="channels 不能为空")
    _validate_channels(requested)

    prefix = _validated_prefix()
    bus = MessageBus(prefix=prefix)
    physical_channels = [bus.channel(channel) for channel in requested]
    physical_prefix = bus.channel("")  # 前缀规则唯一来源：bus.channel("")
    logger.info("SSE 订阅建立: prefix=%s logical=%s physical=%s", prefix, requested, physical_channels)

    async def event_source() -> AsyncIterator[str]:
        client = redis.from_url(settings.redis_url, decode_responses=True)
        pubsub = client.pubsub()
        await pubsub.subscribe(*physical_channels)
        try:
            while True:
                message = await pubsub.get_message(
                    ignore_subscribe_messages=True,
                    timeout=_KEEPALIVE_SECONDS,
                )
                if message is None:
                    yield ": keepalive\n\n"  # 保活注释行
                    continue
                raw_channel = str(message.get("channel", ""))
                if not raw_channel.startswith(physical_prefix):
                    # 配置不一致或有人绕过 MessageBus 发布：丢弃并告警，不泄露物理名
                    logger.warning("SSE 丢弃前缀域外消息: %s", raw_channel)
                    continue
                logical_channel = raw_channel.removeprefix(physical_prefix)
                if not logical_channel.startswith(_ALLOWED_PREFIXES):
                    logger.warning("SSE 丢弃白名单外消息: %s", logical_channel)
                    continue
                payload = {
                    "channel": logical_channel,
                    "payload": json.loads(message["data"]) if message.get("data") else None,
                }
                yield f"data: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"
        finally:
            await pubsub.unsubscribe()
            await client.aclose()

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
