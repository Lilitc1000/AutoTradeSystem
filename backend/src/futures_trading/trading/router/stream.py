"""实时流 API（M3-a）：SSE 转发 Redis 频道。

为什么 SSE 而非 WebSocket：全部数据流都是服务端→前端单向（行情/信号/
回报/心跳）；SSE 是浏览器原生（断线自动重连、事件源语义），比 WS 少
一半复杂度。前端干预走 REST POST，不需要双向通道。

F-78 频道契约：对外只使用**逻辑频道名**（如 `md.tick.rb`），物理 Redis
频道由 `{settings.redis_key_prefix}:{逻辑名}` 构造（与 `MessageBus.channel`
同规则）。订阅时映射为物理名，回包 `channel` 再还原为逻辑名，前端零改动。

F-11 隔离（W12-B1-C02）：SSE 只允许两类逻辑频道——
1. 公共行情 `md.bar.<symbol>` / `md.tick.<symbol>` / `md.quotes.batch`
   （F-78 名称不变；批量行情为精确频道，列表页一条连接即可）；
2. 作用域频道 `trade.fill.acct.<account_id>`、`trade.order.status.acct.<account_id>`、
   `signal.outcome.owner.<owner_id>`。
全局交易频道（`trade.fill` / `trade.order.status` / `signal.outcome`）仅供内部
消费者，SSE 一律 400 `CHANNEL_SCOPE_REQUIRED`；作用域归属在建立订阅时一次性
校验（account 属于当前用户、owner 等于当前用户；admin 可访问任意存在的资源），
越权/不存在 404，查库失败 503，绝不降级到全局频道。
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import AsyncIterator
from typing import Any

import redis.asyncio as redis
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from ...common.settings import settings
from ..infrastructure.messaging.bus import MessageBus
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import TradeAccount, WebUser
from .auth import CurrentUser

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/stream", tags=["stream"])

# 公共行情频道前缀（与 F-78 完全一致，只匹配逻辑名）
_ALLOWED_MARKET_PREFIXES = (
    "md.bar.",
    "md.tick.",
)

# 无后缀的公共行情频道（精确匹配）：列表页批量行情，一条连接拿全品种。
# 用精确集合而非前缀，避免 `md.quotes.batch.evil` 之类被误放行。
_ALLOWED_MARKET_CHANNELS = frozenset({"md.quotes.batch"})

# 全局交易频道：只允许内部消费者订阅，SSE 必须使用作用域频道
_GLOBAL_TRADE_CHANNELS = frozenset({"trade.fill", "trade.order.status", "signal.outcome"})

# 作用域交易频道（逻辑名，带账号/归属 ID 后缀）；group(1)=频道前缀、group(2)=ID
_ACCOUNT_SCOPED_RE = re.compile(r"^(trade\.fill|trade\.order\.status)\.acct\.(\d+)$")
_OWNER_SCOPED_RE = re.compile(r"^(signal\.outcome)\.owner\.(\d+)$")

# Redis 频道前缀只允许字母/数字/下划线/点/连字符；含空白、冒号或通配符即视为配置非法
_PREFIX_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+$")

# 心跳保活间隔（秒）——SSE 经代理时需要定期注释行防断开
_KEEPALIVE_SECONDS = 15

# 单次订阅频道数上限：防止一次请求放大订阅数与作用域查库（每条连接一个 pubsub）
_MAX_CHANNELS = 20


def _channel_allowed(channel: str) -> bool:
    """逻辑频道是否允许经 SSE 订阅（市场公共频道或作用域交易频道）。"""
    return bool(
        channel in _ALLOWED_MARKET_CHANNELS
        or channel.startswith(_ALLOWED_MARKET_PREFIXES)
        or _ACCOUNT_SCOPED_RE.fullmatch(channel)
        or _OWNER_SCOPED_RE.fullmatch(channel)
    )


def _normalize_channel(channel: str) -> str:
    """规范化作用域频道 ID（`acct.007` → `acct.7`），与发布端 int 频道名一致。

    发布端用 `f"...acct.{account_id}"`（int）生成物理频道；请求侧若保留前导零，
    会订阅到不存在的频道而静默收不到消息。这里统一解析为 int 再拼回逻辑名。
    """
    account_match = _ACCOUNT_SCOPED_RE.fullmatch(channel)
    if account_match is not None:
        return f"{account_match.group(1)}.acct.{int(account_match.group(2))}"
    owner_match = _OWNER_SCOPED_RE.fullmatch(channel)
    if owner_match is not None:
        return f"{owner_match.group(1)}.owner.{int(owner_match.group(2))}"
    return channel


def _scoped_ids(channels: list[str]) -> tuple[set[int], set[int]]:
    """从作用域频道提取待校验的 account_id / owner_id 集合。"""
    account_ids: set[int] = set()
    owner_ids: set[int] = set()
    for channel in channels:
        account_match = _ACCOUNT_SCOPED_RE.fullmatch(channel)
        if account_match is not None:
            account_ids.add(int(account_match.group(2)))
            continue
        owner_match = _OWNER_SCOPED_RE.fullmatch(channel)
        if owner_match is not None:
            owner_ids.add(int(owner_match.group(2)))
    return account_ids, owner_ids


def _validate_channels(channels: list[str]) -> list[str]:
    """校验频道白名单并返回规范化后的频道列表（作用域 ID 去前导零、去重）。"""
    if len(channels) > _MAX_CHANNELS:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "CHANNELS_LIMIT_EXCEEDED",
                "message": f"单次订阅频道数不能超过 {_MAX_CHANNELS} 个",
                "context": {"limit": _MAX_CHANNELS, "count": len(channels)},
            },
        )
    normalized: list[str] = []
    seen: set[str] = set()
    for channel in channels:
        if channel in _GLOBAL_TRADE_CHANNELS:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "CHANNEL_SCOPE_REQUIRED",
                    "message": f"交易频道必须按账号/归属订阅，不允许订阅全局频道: {channel}",
                    "context": {"channel": channel},
                },
            )
        if not channel or not _channel_allowed(channel):
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "CHANNEL_NOT_ALLOWED",
                    "message": f"不允许订阅的频道: {channel}",
                    "context": {"channel": channel},
                },
            )
        canonical = _normalize_channel(channel)
        if canonical not in seen:
            seen.add(canonical)
            normalized.append(canonical)
    return normalized


async def _authorize_scoped_channels(channels: list[str], user: WebUser) -> None:
    """一次性校验作用域归属；越权与不存在统一 404（不泄露存在性）。

    admin 可访问任意存在的账号/owner；普通用户只能访问自己的。
    查库失败 503，绝不放行到全局频道。
    """
    account_ids, owner_ids = _scoped_ids(channels)
    if not account_ids and not owner_ids:
        return
    try:
        async with database.session() as session:
            accounts: dict[int, int | None] = {}
            if account_ids:
                rows = (
                    await session.execute(
                        select(TradeAccount.id, TradeAccount.owner_id).where(
                            TradeAccount.id.in_(account_ids)
                        )
                    )
                ).all()
                accounts = {int(row[0]): row[1] for row in rows}
            existing_owners: set[int] = set()
            if owner_ids:
                existing_owners = {
                    int(value)
                    for value in (
                        (
                            await session.execute(
                                select(WebUser.id).where(WebUser.id.in_(owner_ids))
                            )
                        )
                        .scalars()
                        .all()
                    )
                }
    except SQLAlchemyError as exc:
        logger.error("SSE 订阅归属校验查库失败: %s", exc)
        raise HTTPException(
            status_code=503,
            detail={
                "code": "SCOPE_LOOKUP_UNAVAILABLE",
                "message": "无法校验订阅归属，请稍后重试",
                "context": {},
            },
        ) from exc

    is_admin = user.role == "admin"
    for account_id in account_ids:
        owner_id = accounts.get(account_id)
        if account_id not in accounts or (
            not is_admin and (owner_id is None or int(owner_id) != int(user.id))
        ):
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "CHANNEL_SCOPE_FORBIDDEN",
                    "message": "订阅的账号不存在或不属于当前用户",
                    "context": {"channel": f"acct.{account_id}"},
                },
            )
    for owner_id in owner_ids:
        if owner_id not in existing_owners or (not is_admin and owner_id != int(user.id)):
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "CHANNEL_SCOPE_FORBIDDEN",
                    "message": "订阅的归属不存在或不属于当前用户",
                    "context": {"channel": f"owner.{owner_id}"},
                },
            )


def _validated_prefix() -> str:
    """读取并校验 Redis 前缀；空/非法时 fail-closed，绝不回退到裸频道。"""
    prefix = settings.redis_key_prefix
    if not prefix or not _PREFIX_PATTERN.fullmatch(prefix):
        logger.error("redis_key_prefix 非法，拒绝 SSE 订阅: %r", prefix)
        raise HTTPException(status_code=500, detail="实时流频道前缀配置非法")
    return prefix


async def _close_resources(pubsub: Any, client: Any) -> None:
    """关闭 pubsub 与 Redis 连接；关闭阶段异常只告警，不掩盖主错误。"""
    if pubsub is not None:
        try:
            await pubsub.unsubscribe()
        except Exception as exc:  # noqa: BLE001 - 连接已断时取消订阅失败无需上抛
            logger.warning("SSE 取消订阅失败: %s", exc)
        try:
            await pubsub.aclose()
        except Exception as exc:  # noqa: BLE001 - 同上，关闭阶段尽力而为
            logger.warning("SSE 关闭 pubsub 失败: %s", exc)
    if client is not None:
        try:
            await client.aclose()
        except Exception as exc:  # noqa: BLE001 - 同上，关闭阶段尽力而为
            logger.warning("SSE 关闭 Redis 连接失败: %s", exc)


@router.get("")
async def stream(
    user: CurrentUser,
    channels: str = Query(description="逗号分隔频道，如 md.tick.rb,trade.fill.acct.1"),
) -> StreamingResponse:
    """SSE 端点：订阅指定频道，实时转发消息。

    事件格式（与 Redis payload 同构）:
        data: {"channel": "trade.fill.acct.1", "payload": {...}}

    Redis 连接/ping/订阅在返回 StreamingResponse 之前完成：不可用时直接 503，
    避免客户端先收到 200 再以空流失败（S-12 要求可重试的明确错误）。
    """
    requested = [c.strip() for c in channels.split(",") if c.strip()]
    if not requested:
        raise HTTPException(status_code=400, detail="channels 不能为空")
    requested = _validate_channels(requested)
    await _authorize_scoped_channels(requested, user)

    prefix = _validated_prefix()
    bus = MessageBus(prefix=prefix)
    physical_channels = [bus.channel(channel) for channel in requested]
    physical_prefix = bus.channel("")  # 前缀规则唯一来源：bus.channel("")
    logger.info("SSE 订阅建立: prefix=%s logical=%s physical=%s", prefix, requested, physical_channels)

    client: Any = None
    pubsub: Any = None
    try:
        client = redis.from_url(settings.redis_url, decode_responses=True)
        await client.ping()
        pubsub = client.pubsub()
        await pubsub.subscribe(*physical_channels)
    except Exception as exc:  # noqa: BLE001 - Redis 不可用必须 fail-closed 返回 503
        logger.error("SSE 建立订阅失败（Redis 不可用）: %s", exc)
        await _close_resources(pubsub, client)
        raise HTTPException(
            status_code=503,
            detail={
                "code": "STREAM_UNAVAILABLE",
                "message": "实时流暂不可用，请稍后重试",
                "context": {},
            },
        ) from exc

    async def event_source() -> AsyncIterator[str]:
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
                if not _channel_allowed(logical_channel):
                    logger.warning("SSE 丢弃白名单外消息: %s", logical_channel)
                    continue
                payload: dict[str, Any] = {
                    "channel": logical_channel,
                    "payload": json.loads(message["data"]) if message.get("data") else None,
                }
                yield f"data: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"
        finally:
            await _close_resources(pubsub, client)

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
