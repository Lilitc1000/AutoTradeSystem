"""SSE 频道契约测试（F-78 + F-11/W12-B1-C02）。

覆盖逻辑频道名→物理 Redis 频道映射、公共行情白名单、空前缀/非法前缀
fail-closed、回包 `channel` 还原为逻辑名；F-11 作用域频道（`.acct.<id>` /
`.owner.<id>`）的归属校验、频道 ID 规范化与数量上限、全局交易频道拒绝、
Redis 不可用 503、未登录 401。真实 Redis 不可用时集成用例跳过（BLOCKED）。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, cast

import pytest
import redis.exceptions as redis_exceptions
from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError

from futures_trading.common.settings import settings
from futures_trading.trading.infrastructure.messaging.bus import MessageBus
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import stream as stream_module

pytestmark = pytest.mark.asyncio


class _FakePubsub:
    def __init__(self, messages: list[dict[str, Any]] | None = None) -> None:
        self.subscribed: tuple[str, ...] = ()
        self.unsubscribed = False
        self.closed = False
        self._messages = list(messages or [])

    async def subscribe(self, *channels: str) -> None:
        self.subscribed = channels

    async def get_message(self, **_kwargs: Any) -> dict[str, Any] | None:
        if self._messages:
            return self._messages.pop(0)
        return None

    async def unsubscribe(self) -> None:
        self.unsubscribed = True

    async def aclose(self) -> None:
        self.closed = True


class _FakeRedis:
    def __init__(self, pubsub: _FakePubsub) -> None:
        self.pubsub_instance = pubsub
        self.closed = False
        self.pinged = False

    def pubsub(self) -> _FakePubsub:
        return self.pubsub_instance

    async def ping(self) -> bool:
        self.pinged = True
        return True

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


async def _next_data_event(iterator: AsyncGenerator[str, None]) -> dict[str, Any]:
    """持续读取 SSE 生成器，跳过 keepalive，返回首个 data 事件。"""
    while True:
        raw = await iterator.__anext__()
        if str(raw).startswith("data: "):
            return dict(json.loads(str(raw).removeprefix("data: ").strip()))


async def _real_redis_or_skip() -> Any:
    """探测真实 Redis；不可用时跳过用例并记录 BLOCKED 原因。"""
    import redis.asyncio as redis

    probe = redis.from_url(settings.redis_url, decode_responses=True)
    try:
        await probe.ping()
    except Exception as exc:  # noqa: BLE001 - 外部依赖不可得，记为 BLOCKED 跳过
        await probe.aclose()
        pytest.skip(f"BLOCKED: Redis 不可用（{type(exc).__name__}）")
    return probe


async def _wait_subscribed(probe: Any, physical: str) -> None:
    """等待 Redis 侧订阅生效（避免发布早于订阅造成假失败）。"""
    for _ in range(150):
        counts = await probe.pubsub_numsub(physical)
        if counts and counts[0][1] > 0:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"订阅未在超时内生效: {physical}")


def _user(user_id: int, role: str = "user") -> models.WebUser:
    return models.WebUser(id=user_id, username=f"user-{user_id}", password_hash="x", role=role)


@pytest.fixture
async def stream_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    """注入真实 PG（无 ATS_TEST_DATABASE_URL 时自动跳过）。"""
    monkeypatch.setattr(stream_module, "database", db)
    async with db.session() as session:
        for user_id, role in ((101, "user"), (102, "user"), (103, "admin")):
            session.add(
                models.WebUser(
                    id=user_id,
                    username=f"user-{user_id}",
                    password_hash="x",
                    role=role,
                    status="active",
                )
            )
        await session.flush()
        for account_id, owner_id in ((201, 101), (202, 102)):
            session.add(
                models.TradeAccount(
                    id=account_id,
                    owner_id=owner_id,
                    name=f"acct-{account_id}",
                    broker_id="9999",
                    user_id=f"u-{account_id}",
                    encrypted_password="x",
                    md_front="tcp://md",
                    trade_front=f"tcp://td-{account_id}",
                )
            )
    return db


# ---- F-78：公共行情频道（行为保持不变）----


async def test_logical_channels_map_to_prefixed_physical(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """逻辑名订阅侧映射为 `{prefix}:{logical}`，白名单仍作用于逻辑名。"""
    fake = _install_fake_redis(monkeypatch)
    response = await stream_module.stream(user=_user(101), channels="md.tick.rb,md.bar.rb")
    assert await _prime_stream(response) == ": keepalive\n\n"
    assert fake.pubsub_instance.subscribed == (
        f"{settings.redis_key_prefix}:md.tick.rb",
        f"{settings.redis_key_prefix}:md.bar.rb",
    )
    assert fake.closed is True


async def test_prefix_is_configurable(monkeypatch: pytest.MonkeyPatch) -> None:
    """物理前缀跟随配置，回包仍只暴露逻辑名。"""
    monkeypatch.setattr(settings, "redis_key_prefix", "test")
    fake = _install_fake_redis(
        monkeypatch,
        [{"type": "message", "channel": "test:md.tick.rb", "data": '{"symbol": "rb", "last": "1"}'}],
    )
    response = await stream_module.stream(user=_user(101), channels="md.tick.rb")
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
                "channel": f"{settings.redis_key_prefix}:md.bar.rb",
                "data": '{"symbol": "rb", "final": true}',
            }
        ],
    )
    response = await stream_module.stream(user=_user(101), channels="md.bar.rb")
    event = await _first_event(response)
    assert event["channel"] == "md.bar.rb"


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
    response = await stream_module.stream(user=_user(101), channels="md.tick.rb")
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
    response = await stream_module.stream(user=_user(101), channels="md.tick.rb")
    event = await _first_event(response)
    assert event["channel"] == "md.tick.rb"


async def test_quotes_batch_channel_is_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """列表页批量行情：md.quotes.batch 是精确白名单频道，一条连接可订阅。"""
    fake = _install_fake_redis(
        monkeypatch,
        [
            {
                "type": "message",
                "channel": f"{settings.redis_key_prefix}:md.quotes.batch",
                "data": '{"type": "quotes.batch", "count": 86, "quotes": {}}',
            }
        ],
    )
    response = await stream_module.stream(user=_user(101), channels="md.quotes.batch")
    event = await _first_event(response)
    assert fake.pubsub_instance.subscribed == (
        f"{settings.redis_key_prefix}:md.quotes.batch",
    )
    assert event["channel"] == "md.quotes.batch"
    assert event["payload"] == {"type": "quotes.batch", "count": 86, "quotes": {}}


@pytest.mark.parametrize(
    "channel",
    ["md.quotes", "md.quotes.batch.evil", "md.quotes.bat", "md.quotes.batch.1"],
)
async def test_quotes_batch_lookalike_channels_are_rejected(channel: str) -> None:
    """批量行情只允许精确频道名，前缀变形/后缀伪造一律 400（fail-closed）。"""
    with pytest.raises(HTTPException) as exc:
        await stream_module.stream(user=_user(101), channels=channel)
    assert exc.value.status_code == 400
    assert exc.value.detail["code"] == "CHANNEL_NOT_ALLOWED"


# ---- F-11：全局交易频道一律拒绝（必须使用作用域频道）----


@pytest.mark.parametrize("channel", ["trade.fill", "trade.order.status", "signal.outcome"])
async def test_global_trade_channels_require_scope(channel: str) -> None:
    """全局交易频道对 SSE 关闭，400 CHANNEL_SCOPE_REQUIRED，不降级。"""
    with pytest.raises(HTTPException) as exc:
        await stream_module.stream(user=_user(101), channels=channel)
    assert exc.value.status_code == 400
    assert exc.value.detail["code"] == "CHANNEL_SCOPE_REQUIRED"


@pytest.mark.parametrize(
    "channel",
    ["trade.order", "trade.order.cancel", "trade.account", "maintenance:control", "internal.secret"],
)
async def test_whitelist_rejects_internal_channels(channel: str) -> None:
    """未登记逻辑频道一律 400（fail-closed）。"""
    with pytest.raises(HTTPException) as exc:
        await stream_module.stream(user=_user(101), channels=channel)
    assert exc.value.status_code == 400


async def test_whitelist_rejects_physical_channel_name() -> None:
    """前端只能传逻辑名；带物理前缀的请求 400。"""
    with pytest.raises(HTTPException) as exc:
        await stream_module.stream(
            user=_user(101), channels=f"{settings.redis_key_prefix}:md.tick.rb"
        )
    assert exc.value.status_code == 400


@pytest.mark.parametrize("prefix", ["", "bad:prefix", "bad prefix", "bad*prefix", "bad/prefix"])
async def test_invalid_prefix_fail_closed(monkeypatch: pytest.MonkeyPatch, prefix: str) -> None:
    """空前缀/非法前缀拒绝订阅，绝不回退到裸频道（不创建 Redis 连接）。"""
    monkeypatch.setattr(settings, "redis_key_prefix", prefix)

    def _unexpected_redis(*_a: Any, **_k: Any) -> None:
        raise AssertionError("非法前缀不得创建 Redis 连接")

    monkeypatch.setattr(stream_module.redis, "from_url", _unexpected_redis)
    with pytest.raises(HTTPException) as exc:
        await stream_module.stream(user=_user(101), channels="md.tick.rb")
    assert exc.value.status_code == 500


# ---- F-11：作用域频道归属校验 ----


async def test_user_cannot_subscribe_other_account(
    stream_db: Database,  # noqa: ARG001 - fixture 注入 PG
) -> None:
    """A 订阅 B 的 account 频道 → 404（不泄露存在性）。"""
    with pytest.raises(HTTPException) as exc:
        await stream_module.stream(user=_user(101), channels="trade.fill.acct.202")
    assert exc.value.status_code == 404


async def test_user_cannot_subscribe_other_owner(
    stream_db: Database,  # noqa: ARG001 - fixture 注入 PG
) -> None:
    """A 订阅 B 的 owner 频道 → 404。"""
    with pytest.raises(HTTPException) as exc:
        await stream_module.stream(user=_user(101), channels="signal.outcome.owner.102")
    assert exc.value.status_code == 404


async def test_user_subscribes_own_scoped_channels_and_receives(
    stream_db: Database,  # noqa: ARG001 - fixture 注入 PG
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 订阅自己的 acct/owner 频道可建立并收到消息（channel 回显逻辑名）。"""
    physical = f"{settings.redis_key_prefix}:trade.fill.acct.201"
    fake = _install_fake_redis(
        monkeypatch,
        [{"type": "message", "channel": physical, "data": '{"account_id": 201}'}],
    )
    response = await stream_module.stream(
        user=_user(101),
        channels="trade.fill.acct.201,signal.outcome.owner.101",
    )
    event = await _first_event(response)
    assert fake.pubsub_instance.subscribed == (
        f"{settings.redis_key_prefix}:trade.fill.acct.201",
        f"{settings.redis_key_prefix}:signal.outcome.owner.101",
    )
    assert event["channel"] == "trade.fill.acct.201"
    assert event["payload"] == {"account_id": 201}


async def test_existing_but_ownerless_account_is_404_for_regular_user(
    stream_db: Database,
) -> None:
    """历史无 owner 账号不能被普通用户订阅（fail-closed）。"""
    async with stream_db.session() as session:
        session.add(
            models.TradeAccount(
                id=203,
                owner_id=None,
                name="legacy",
                broker_id="9999",
                user_id="u-203",
                encrypted_password="x",
                md_front="tcp://md",
                trade_front="tcp://td-203",
            )
        )
    with pytest.raises(HTTPException) as exc:
        await stream_module.stream(user=_user(101), channels="trade.fill.acct.203")
    assert exc.value.status_code == 404


async def test_admin_can_subscribe_any_existing_scope(
    stream_db: Database,  # noqa: ARG001 - fixture 注入 PG
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """admin 可指定任意存在的账号/owner。"""
    fake = _install_fake_redis(monkeypatch)
    response = await stream_module.stream(
        user=_user(103, role="admin"),
        channels="trade.order.status.acct.202,signal.outcome.owner.102",
    )
    assert await _prime_stream(response) == ": keepalive\n\n"
    assert fake.pubsub_instance.subscribed == (
        f"{settings.redis_key_prefix}:trade.order.status.acct.202",
        f"{settings.redis_key_prefix}:signal.outcome.owner.102",
    )


async def test_missing_scope_targets_are_404(
    stream_db: Database,  # noqa: ARG001 - fixture 注入 PG
) -> None:
    """不存在的 account/owner 一律 404。"""
    with pytest.raises(HTTPException) as account_exc:
        await stream_module.stream(user=_user(101), channels="trade.fill.acct.999")
    assert account_exc.value.status_code == 404
    with pytest.raises(HTTPException) as owner_exc:
        await stream_module.stream(user=_user(101), channels="signal.outcome.owner.999")
    assert owner_exc.value.status_code == 404


async def test_scope_permission_does_not_leak_existence(
    stream_db: Database,  # noqa: ARG001 - fixture 注入 PG
) -> None:
    """越权与不存在返回同一状态码与错误码（不泄露存在性）。"""
    with pytest.raises(HTTPException) as forbidden:
        await stream_module.stream(user=_user(101), channels="trade.fill.acct.202")
    with pytest.raises(HTTPException) as missing:
        await stream_module.stream(user=_user(101), channels="trade.fill.acct.999")
    assert forbidden.value.status_code == missing.value.status_code == 404
    assert forbidden.value.detail["code"] == missing.value.detail["code"]


async def test_scoped_channel_ids_are_normalized_and_deduplicated(
    stream_db: Database,  # noqa: ARG001 - fixture 注入 PG
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`acct.0201`/`acct.201` 规范化到发布端的 int 频道名，且去重只订阅一次。"""
    fake = _install_fake_redis(monkeypatch)
    response = await stream_module.stream(
        user=_user(101),
        channels="trade.fill.acct.0201,trade.fill.acct.201,signal.outcome.owner.0101",
    )
    assert await _prime_stream(response) == ": keepalive\n\n"
    assert fake.pubsub_instance.subscribed == (
        f"{settings.redis_key_prefix}:trade.fill.acct.201",
        f"{settings.redis_key_prefix}:signal.outcome.owner.101",
    )


class _BrokenDatabase:
    """归属查询即失败的库（模拟 DB 不可用）。"""

    @asynccontextmanager
    async def session(self) -> AsyncIterator[Any]:
        raise SQLAlchemyError("db down")
        yield  # pragma: no cover


async def test_scope_lookup_db_error_is_503(monkeypatch: pytest.MonkeyPatch) -> None:
    """作用域查库失败 → 503（fail-closed，不建立 SSE、不降级全局频道）。"""
    monkeypatch.setattr(stream_module, "database", _BrokenDatabase())

    def _unexpected_redis(*_a: Any, **_k: Any) -> None:
        raise AssertionError("查库失败不得创建 Redis 连接")

    monkeypatch.setattr(stream_module.redis, "from_url", _unexpected_redis)
    with pytest.raises(HTTPException) as exc:
        await stream_module.stream(user=_user(101), channels="trade.fill.acct.201")
    assert exc.value.status_code == 503
    assert exc.value.detail["code"] == "SCOPE_LOOKUP_UNAVAILABLE"


class _DeadRedis:
    """ping 失败的真实客户端替身（Redis 不可用）。"""

    def __init__(self) -> None:
        self.closed = False
        self.pubsub_called = False

    def pubsub(self) -> Any:
        self.pubsub_called = True
        raise AssertionError("ping 失败后不得创建 pubsub")

    async def ping(self) -> bool:
        raise redis_exceptions.ConnectionError("connection refused")

    async def aclose(self) -> None:
        self.closed = True


async def test_redis_unavailable_is_503_before_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    """Redis 连接/ping 失败 → 建立 SSE 前返回 503，且关闭客户端。"""
    dead = _DeadRedis()
    monkeypatch.setattr(stream_module.redis, "from_url", lambda *_a, **_k: dead)
    with pytest.raises(HTTPException) as exc:
        await stream_module.stream(user=_user(101), channels="md.tick.rb")
    assert exc.value.status_code == 503
    assert exc.value.detail["code"] == "STREAM_UNAVAILABLE"
    assert dead.closed is True
    assert dead.pubsub_called is False


class _SubscribeFailPubsub(_FakePubsub):
    async def subscribe(self, *_channels: str) -> None:
        raise redis_exceptions.ConnectionError("subscribe failed")


async def test_redis_subscribe_failure_is_503_and_closes_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """订阅失败同样 503，并关闭 pubsub/client（异常路径不泄漏连接）。"""
    pubsub = _SubscribeFailPubsub()
    fake = _FakeRedis(pubsub)
    monkeypatch.setattr(stream_module.redis, "from_url", lambda *_a, **_k: fake)
    with pytest.raises(HTTPException) as exc:
        await stream_module.stream(user=_user(101), channels="md.tick.rb")
    assert exc.value.status_code == 503
    assert pubsub.unsubscribed is True
    assert pubsub.closed is True
    assert fake.closed is True


async def test_too_many_channels_is_400(monkeypatch: pytest.MonkeyPatch) -> None:
    """单次订阅超过上限 → 400，且不创建 Redis 连接（防放大订阅/查库）。"""

    def _unexpected_redis(*_a: Any, **_k: Any) -> None:
        raise AssertionError("超限请求不得创建 Redis 连接")

    monkeypatch.setattr(stream_module.redis, "from_url", _unexpected_redis)
    channels = ",".join(f"md.tick.s{i}" for i in range(stream_module._MAX_CHANNELS + 1))
    with pytest.raises(HTTPException) as exc:
        await stream_module.stream(user=_user(101), channels=channels)
    assert exc.value.status_code == 400
    assert exc.value.detail["code"] == "CHANNELS_LIMIT_EXCEEDED"


async def test_max_channels_boundary_is_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """恰好上限的频道数仍可建立订阅。"""
    fake = _install_fake_redis(monkeypatch)
    channels = ",".join(f"md.tick.s{i}" for i in range(stream_module._MAX_CHANNELS))
    response = await stream_module.stream(user=_user(101), channels=channels)
    assert await _prime_stream(response) == ": keepalive\n\n"
    assert len(fake.pubsub_instance.subscribed) == stream_module._MAX_CHANNELS


# ---- 未登录 401（路由依赖链）----


async def _asgi_get(app: Any, path: str, query_string: str) -> int:
    """最小 ASGI GET 调用（测试环境无 httpx，不能使用 TestClient）。"""
    messages: list[dict[str, Any]] = []
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query_string.encode(),
        "headers": [],
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("testclient", 1),
        "root_path": "",
    }

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    await app(scope, receive, send)
    return int(next(m["status"] for m in messages if m["type"] == "http.response.start"))


async def test_unauthenticated_stream_is_401() -> None:
    """未登录订阅 SSE → 401，且不创建 Redis 连接。"""
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(stream_module.router)
    assert await _asgi_get(app, "/api/stream", "channels=md.tick.rb") == 401


# ---- 真实 Redis 集成 ----


def _unique_prefix() -> str:
    return f"atstest{uuid.uuid4().hex[:8]}"


async def test_real_redis_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    """真实 Redis 集成：发布物理频道，SSE 回包逻辑频道；无 Redis 时跳过（BLOCKED）。"""
    probe = await _real_redis_or_skip()
    prefix = _unique_prefix()
    physical = f"{prefix}:md.tick.rb"
    monkeypatch.setattr(settings, "redis_key_prefix", prefix)
    response = await stream_module.stream(user=_user(101), channels="md.tick.rb")
    iterator = cast(AsyncGenerator[str, None], response.body_iterator)
    try:
        await _wait_subscribed(probe, physical)
        await probe.publish(physical, '{"symbol": "rb", "last": "1"}')
        event = await asyncio.wait_for(_next_data_event(iterator), timeout=5)
        assert event["channel"] == "md.tick.rb"
        assert event["payload"] == {"symbol": "rb", "last": "1"}
    finally:
        await iterator.aclose()
        await probe.aclose()


async def test_real_redis_dual_account_scoped_channels_are_isolated(
    stream_db: Database,  # noqa: ARG001 - fixture 注入 PG（A=101/acct201，B=102/acct202）
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实 Redis + PG：A 只收自己的 acct 频道，B 的 acct 消息不会串到 A。"""
    probe = await _real_redis_or_skip()
    prefix = _unique_prefix()
    monkeypatch.setattr(settings, "redis_key_prefix", prefix)
    monkeypatch.setattr(stream_module, "_KEEPALIVE_SECONDS", 0.1)
    response = await stream_module.stream(user=_user(101), channels="trade.fill.acct.201")
    iterator = cast(AsyncGenerator[str, None], response.body_iterator)
    try:
        await _wait_subscribed(probe, f"{prefix}:trade.fill.acct.201")
        await probe.publish(f"{prefix}:trade.fill.acct.201", '{"account_id": 201, "quantity": 1}')
        event = await asyncio.wait_for(_next_data_event(iterator), timeout=5)
        assert event["channel"] == "trade.fill.acct.201"
        assert event["payload"] == {"account_id": 201, "quantity": 1}
        # 向 B 的频道发布：A 未订阅，只能读到 keepalive，不得收到 B 的数据
        await probe.publish(f"{prefix}:trade.fill.acct.202", '{"account_id": 202, "quantity": 9}')
        line = await asyncio.wait_for(iterator.__anext__(), timeout=2)
        assert str(line).startswith(": keepalive")
    finally:
        await iterator.aclose()
        await probe.aclose()


async def test_real_redis_order_status_and_owner_channels_round_trip(
    stream_db: Database,  # noqa: ARG001 - fixture 注入 PG
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实 Redis：`trade.order.status.acct.*` 与 `signal.outcome.owner.*` 双写频道往返。"""
    probe = await _real_redis_or_skip()
    prefix = _unique_prefix()
    monkeypatch.setattr(settings, "redis_key_prefix", prefix)
    response = await stream_module.stream(
        user=_user(101),
        channels="trade.order.status.acct.201,signal.outcome.owner.101",
    )
    iterator = cast(AsyncGenerator[str, None], response.body_iterator)
    try:
        for logical in ("trade.order.status.acct.201", "signal.outcome.owner.101"):
            await _wait_subscribed(probe, f"{prefix}:{logical}")
        await probe.publish(
            f"{prefix}:trade.order.status.acct.201",
            '{"account_id": 201, "order_id": "o-1", "status": "SUBMITTED"}',
        )
        status_event = await asyncio.wait_for(_next_data_event(iterator), timeout=5)
        assert status_event["channel"] == "trade.order.status.acct.201"
        assert status_event["payload"]["status"] == "SUBMITTED"
        await probe.publish(
            f"{prefix}:signal.outcome.owner.101",
            '{"owner_id": 101, "instance_id": 7, "outcome": "ACCEPTED"}',
        )
        outcome_event = await asyncio.wait_for(_next_data_event(iterator), timeout=5)
        assert outcome_event["channel"] == "signal.outcome.owner.101"
        assert outcome_event["payload"]["owner_id"] == 101
    finally:
        await iterator.aclose()
        await probe.aclose()


async def test_real_redis_internal_global_channel_still_works(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """内部消费者仍可发布/订阅全局 `trade.fill`（SSE 只是不再暴露它）。"""
    probe = await _real_redis_or_skip()
    prefix = _unique_prefix()
    monkeypatch.setattr(settings, "redis_key_prefix", prefix)
    bus = MessageBus(prefix=prefix)
    physical = f"{prefix}:trade.fill"

    async def _first_internal() -> tuple[str, dict[str, Any]]:
        agen = bus.subscribe("trade.fill")
        try:
            async for channel, payload in agen:
                return channel, payload
        finally:
            await agen.aclose()

    task = asyncio.create_task(_first_internal())
    try:
        await _wait_subscribed(probe, physical)
        await probe.publish(physical, '{"account_id": 201, "quantity": 1}')
        channel, payload = await asyncio.wait_for(task, timeout=5)
        assert channel == "trade.fill"
        assert payload == {"account_id": 201, "quantity": 1}
    finally:
        await bus.close()
        await probe.aclose()
