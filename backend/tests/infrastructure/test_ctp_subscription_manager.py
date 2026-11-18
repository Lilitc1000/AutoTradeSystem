"""F80-C1 订阅控制/状态/能力探测：want、subs、capability、首 tick、幂等。

不依赖真实 Redis/CTP：FakeRedis 只实现 manager 与 store 使用的命令；
时间通过 ``now`` 固定，探测窗口显式推进。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import pytest

from futures_trading.trading.application.ctp_subscription_registry import (
    POSITION,
    PROTECTIVE,
    STRATEGY,
    CtpSubscriptionRegistry,
    InMemorySubscriptionStore,
)
from futures_trading.trading.infrastructure.ctp import subscription_manager as sm
from futures_trading.trading.infrastructure.ctp.subscription_manager import (
    SUBSCRIBE_CHANNEL,
    UNSUBSCRIBE_CHANNEL,
    CtpDemandCollector,
    CtpSubscriptionManager,
    PersistentDemandSnapshot,
    RedisSubscriptionStore,
    SubscriptionState,
    apply_snapshot,
)

NOW = datetime(2026, 11, 13, 10, 0, 0)
ACCOUNT = 331
OTHER_ACCOUNT = 332
CONTRACT = "rb2701"
PREFIX = "autotrade"


class FakeRedis:
    """manager/store 所需命令的 Redis 替身（hash/string/TTL/删除）。"""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.strings: dict[str, str] = {}
        self.expirations: dict[str, int | None] = {}
        self.deleted: list[str] = []

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))

    async def hset(
        self,
        key: str,
        field: str | None = None,
        value: str | None = None,
        mapping: dict[str, str] | None = None,
    ) -> None:
        target = self.hashes.setdefault(key, {})
        if mapping:
            target.update(mapping)
        if field is not None and value is not None:
            target[field] = value

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.strings[key] = value
        self.expirations[key] = ex

    async def get(self, key: str) -> str | None:
        return self.strings.get(key)

    async def delete(self, key: str) -> None:
        self.deleted.append(key)
        self.hashes.pop(key, None)
        self.strings.pop(key, None)
        self.expirations.pop(key, None)


class FakePublisher:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, channel: str, payload: dict[str, Any]) -> None:
        self.calls.append((channel, payload))


def _manager(
    redis: FakeRedis | None = None,
    *,
    publish: FakePublisher | None = None,
    trading_window: bool = True,
    now: datetime = NOW,
) -> tuple[CtpSubscriptionManager, FakeRedis]:
    client = redis or FakeRedis()
    manager = CtpSubscriptionManager(
        client,
        served_account_id=ACCOUNT,
        publish=publish,
        prefix=PREFIX,
        first_tick_timeout_seconds=15,
        capability_ttl_seconds=3600,
        now=lambda: now,
        trading_window=lambda _contracts: trading_window,
    )
    return manager, client


def _capability(redis: FakeRedis, contract: str = CONTRACT) -> dict[str, Any]:
    raw = redis.strings[f"{PREFIX}:md:ctp:capability:{ACCOUNT}:{contract}"]
    return json.loads(raw)


# ---------------------------------------------------------------- want store


async def test_want_store_roundtrip_uses_account_key() -> None:
    """want 集合按账号隔离写入 Redis hash（C1-1/C1-4）。"""
    redis = FakeRedis()
    store = RedisSubscriptionStore(redis, prefix=PREFIX)

    await store.save(ACCOUNT, {CONTRACT: {"sources": [POSITION]}})

    assert f"{PREFIX}:md:ctp:want:{ACCOUNT}" in redis.hashes
    loaded = await store.load(ACCOUNT)
    assert json.loads(str(loaded[CONTRACT])) == {"sources": [POSITION]}
    # 不同账号不共享
    assert await store.load(OTHER_ACCOUNT) == {}

    await store.clear(ACCOUNT)
    assert await store.load(ACCOUNT) == {}


# ---------------------------------------------------------------- 订阅状态


async def test_request_subscribe_is_idempotent_and_publishes_once() -> None:
    """重复订阅同一合约：状态 pending，控制消息只发一次（C1 幂等）。"""
    publisher = FakePublisher()
    manager, redis = _manager(publish=publisher)

    first = await manager.request_subscribe(ACCOUNT, [CONTRACT], reason="POSITION")
    second = await manager.request_subscribe(ACCOUNT, [CONTRACT], reason="POSITION")

    assert first == (CONTRACT,)
    assert second == ()
    assert len(publisher.calls) == 1
    channel, payload = publisher.calls[0]
    assert channel == SUBSCRIBE_CHANNEL
    assert payload["account_id"] == ACCOUNT
    assert payload["contracts"] == [CONTRACT]
    status = await manager.state(ACCOUNT, CONTRACT)
    assert status is not None
    assert status.state is SubscriptionState.PENDING
    assert status.capability.value == "unknown"
    assert status.first_tick_deadline == NOW + timedelta(seconds=15)
    assert redis.hashes[f"{PREFIX}:md:ctp:subs:{ACCOUNT}"][CONTRACT]


async def test_tick_marks_subscribed_and_writes_verified_capability() -> None:
    """首 tick 才把能力置 verified；写入 TTL 1h 的 capability 键。"""
    manager, redis = _manager()
    await manager.request_subscribe(ACCOUNT, [CONTRACT], reason="POSITION")

    await manager.on_tick(ACCOUNT, CONTRACT, now=NOW + timedelta(seconds=2))

    status = await manager.state(ACCOUNT, CONTRACT)
    assert status is not None
    assert status.state is SubscriptionState.SUBSCRIBED
    assert status.capability.value == "verified"
    assert status.first_tick_deadline is None
    assert _capability(redis)["capability"] == "verified"
    assert redis.expirations[f"{PREFIX}:md:ctp:capability:{ACCOUNT}:{CONTRACT}"] == 3600


async def test_probe_timeout_in_trading_window_is_no_tick() -> None:
    """交易时段首 tick 超时 → no_tick，不假设有行情（C1-5）。"""
    manager, redis = _manager(trading_window=True)
    await manager.request_subscribe(ACCOUNT, [CONTRACT], reason="POSITION")

    results = await manager.check_probes(now=NOW + timedelta(seconds=15))

    assert len(results) == 1
    assert results[0][0] == ACCOUNT
    assert results[0][1] == CONTRACT
    assert results[0][2].value == "no_tick"
    status = await manager.state(ACCOUNT, CONTRACT)
    assert status is not None
    assert status.capability.value == "no_tick"
    assert status.reason == "CTP_NO_TICK"
    assert _capability(redis)["reason"] == "CTP_NO_TICK"


async def test_probe_timeout_outside_trading_window_is_market_closed() -> None:
    """非交易时段无 tick → market_closed（与权限缺失分开）。"""
    manager, redis = _manager(trading_window=False)
    await manager.request_subscribe(ACCOUNT, [CONTRACT], reason="POSITION")

    await manager.check_probes(now=NOW + timedelta(seconds=15))

    status = await manager.state(ACCOUNT, CONTRACT)
    assert status is not None
    assert status.capability.value == "market_closed"
    assert status.reason == "MARKET_CLOSED"
    assert _capability(redis)["capability"] == "market_closed"


async def test_denied_subscription_is_not_retried_automatically() -> None:
    """柜台明确拒绝 → denied，周期重发不刷屏；状态可查。"""
    manager, redis = _manager()
    await manager.request_subscribe(ACCOUNT, [CONTRACT], reason="POSITION")
    await manager.mark_denied(ACCOUNT, CONTRACT, error_id=7, error_msg="no permission")

    retry = await manager.request_subscribe(ACCOUNT, [CONTRACT], reason="POSITION")

    assert retry == ()
    status = await manager.state(ACCOUNT, CONTRACT)
    assert status is not None
    assert status.state is SubscriptionState.DENIED
    assert status.capability.value == "denied"
    assert _capability(redis)["reason"] == "CTP_PERMISSION_DENIED"


async def test_unsubscribe_is_idempotent_and_failure_retries() -> None:
    """退订排队/成功不重复发送；失败回 subscribed 供下一轮重试。"""
    publisher = FakePublisher()
    manager, _redis = _manager(publish=publisher)
    await manager.request_subscribe(ACCOUNT, [CONTRACT], reason="POSITION")
    await manager.on_tick(ACCOUNT, CONTRACT)

    first = await manager.request_unsubscribe(ACCOUNT, [CONTRACT], reason="REFERENCE_ZERO")
    second = await manager.request_unsubscribe(ACCOUNT, [CONTRACT], reason="REFERENCE_ZERO")
    assert first == (CONTRACT,)
    assert second == ()
    assert publisher.calls[-1][0] == UNSUBSCRIBE_CHANNEL

    await manager.mark_unsubscribe_failed(ACCOUNT, CONTRACT, error_id=1)
    failed = await manager.state(ACCOUNT, CONTRACT)
    assert failed is not None
    assert failed.state is SubscriptionState.SUBSCRIBED

    retry = await manager.request_unsubscribe(ACCOUNT, [CONTRACT], reason="REFERENCE_ZERO")
    assert retry == (CONTRACT,)

    await manager.mark_unsubscribed(ACCOUNT, CONTRACT)
    done = await manager.state(ACCOUNT, CONTRACT)
    assert done is not None
    assert done.state is SubscriptionState.UNSUBSCRIBED
    assert done.capability.value == "unknown"


async def test_unserved_account_is_marked_session_down_without_publish() -> None:
    """单账号限制：其他账号请求写 session_down，不发控制消息（C1-4）。"""
    publisher = FakePublisher()
    manager, redis = _manager(publish=publisher)

    accepted = await manager.request_subscribe(OTHER_ACCOUNT, [CONTRACT], reason="POSITION")

    assert accepted == ()
    assert publisher.calls == []
    raw = redis.strings[f"{PREFIX}:md:ctp:capability:{OTHER_ACCOUNT}:{CONTRACT}"]
    payload = json.loads(raw)
    assert payload["capability"] == "session_down"
    assert payload["reason"] == "CTP_SESSION_UNAVAILABLE"
    assert await manager.state(OTHER_ACCOUNT, CONTRACT) is None


async def test_session_down_and_recovery_reset_probe() -> None:
    """断线 → session_down；重连 → 回到 pending 并重新开始首 tick 探测。"""
    manager, redis = _manager()
    await manager.request_subscribe(ACCOUNT, [CONTRACT], reason="POSITION")
    await manager.on_tick(ACCOUNT, CONTRACT)

    affected = await manager.mark_session_down(ACCOUNT, now=NOW + timedelta(seconds=5))
    assert affected == (CONTRACT,)
    down = await manager.state(ACCOUNT, CONTRACT)
    assert down is not None
    assert down.capability.value == "session_down"
    assert _capability(redis)["capability"] == "session_down"

    recovered = await manager.mark_session_up(ACCOUNT, now=NOW + timedelta(seconds=10))
    assert recovered == (CONTRACT,)
    up = await manager.state(ACCOUNT, CONTRACT)
    assert up is not None
    assert up.state is SubscriptionState.PENDING
    assert up.capability.value == "unknown"
    assert up.first_tick_deadline == NOW + timedelta(seconds=25)


async def test_reset_session_forces_full_resubscribe_on_restart() -> None:
    """进程重启：清空旧 subs 状态，首轮必须重新订阅（不能误以为已订阅）。"""
    manager, _redis = _manager()
    await manager.request_subscribe(ACCOUNT, [CONTRACT], reason="POSITION")
    await manager.on_tick(ACCOUNT, CONTRACT)

    await manager.reset_session(ACCOUNT)

    assert await manager.state(ACCOUNT, CONTRACT) is None
    resubscribed = await manager.request_subscribe(ACCOUNT, [CONTRACT], reason="PERSISTENT")
    assert resubscribed == (CONTRACT,)


# ---------------------------------------------------------------- 控制消息重发


async def test_pending_subscribe_is_resent_after_resend_window() -> None:
    """控制消息丢在 worker 未就绪窗口时，pending 到 30s 必须重发，不永久丢。"""
    publisher = FakePublisher()
    manager, _redis = _manager(publish=publisher)
    await manager.request_subscribe(ACCOUNT, [CONTRACT], reason="POSITION", now=NOW)
    assert len(publisher.calls) == 1

    early = await manager.request_subscribe(
        ACCOUNT, [CONTRACT], reason="POSITION", now=NOW + timedelta(seconds=29)
    )
    assert early == ()
    assert len(publisher.calls) == 1

    resent = await manager.request_subscribe(
        ACCOUNT, [CONTRACT], reason="POSITION", now=NOW + timedelta(seconds=30)
    )
    assert resent == (CONTRACT,)
    assert len(publisher.calls) == 2
    status = await manager.state(ACCOUNT, CONTRACT)
    assert status is not None
    assert status.state is SubscriptionState.PENDING
    assert status.since == NOW + timedelta(seconds=30)


async def test_pending_unsubscribe_is_resent_after_resend_window() -> None:
    """退订消息丢失时，pending_unsub 到 30s 重发，不能永久停在待退订。"""
    publisher = FakePublisher()
    manager, _redis = _manager(publish=publisher)
    await manager.request_subscribe(ACCOUNT, [CONTRACT], reason="POSITION", now=NOW)
    await manager.on_tick(ACCOUNT, CONTRACT, now=NOW)

    first = await manager.request_unsubscribe(
        ACCOUNT, [CONTRACT], reason="REFERENCE_ZERO", now=NOW
    )
    assert first == (CONTRACT,)
    unwaiting_calls = len(publisher.calls)

    early = await manager.request_unsubscribe(
        ACCOUNT, [CONTRACT], reason="REFERENCE_ZERO", now=NOW + timedelta(seconds=29)
    )
    assert early == ()
    assert len(publisher.calls) == unwaiting_calls

    resent = await manager.request_unsubscribe(
        ACCOUNT, [CONTRACT], reason="REFERENCE_ZERO", now=NOW + timedelta(seconds=30)
    )
    assert resent == (CONTRACT,)
    assert len(publisher.calls) == unwaiting_calls + 1
    status = await manager.state(ACCOUNT, CONTRACT)
    assert status is not None
    assert status.state is SubscriptionState.PENDING_UNSUB
    assert status.since == NOW + timedelta(seconds=30)


# ---------------------------------------------------------------- 来源采集


class _Reader:
    def __init__(self) -> None:
        self.fail = False
        self.active = frozenset({ACCOUNT})
        self.position = frozenset({CONTRACT})
        self.local_position = frozenset()
        self.strategy = frozenset({"ag2701"})
        self.protective = frozenset({"cu2701"})
        self.pending = frozenset()

    async def active_account_ids(self) -> frozenset[int]:
        if self.fail:
            raise RuntimeError("db down")
        return self.active

    async def broker_position_contracts(self, _account_id: int) -> frozenset[str]:
        if self.fail:
            raise RuntimeError("redis down")
        return self.position

    async def local_position_contracts(self, _account_id: int) -> frozenset[str]:
        return self.local_position

    async def strategy_contracts(self, _account_id: int) -> frozenset[str]:
        return self.strategy

    async def protective_contracts(self, _account_id: int) -> frozenset[str]:
        return self.protective

    async def pending_order_contracts(self, _account_id: int) -> frozenset[str]:
        return self.pending


async def test_collector_combines_sources_and_fails_closed() -> None:
    """来源并集；读取失败返回 None（调用方不得当成来源为空）。"""
    reader = _Reader()
    collector = CtpDemandCollector(reader)

    snapshot = await collector.collect(ACCOUNT)
    assert snapshot is not None
    assert snapshot.all_contracts() == frozenset({CONTRACT, "ag2701", "cu2701"})

    reader.fail = True
    assert await collector.collect(ACCOUNT) is None
    assert await collector.active_account_ids() is None


async def test_apply_snapshot_merges_all_persistent_sources() -> None:
    """一轮采集按四来源写入注册表，来源摘要可区分。"""
    registry = CtpSubscriptionRegistry(
        InMemorySubscriptionStore(), grace_seconds=300, now=lambda: NOW
    )
    snapshot = PersistentDemandSnapshot(
        account_id=ACCOUNT,
        position=frozenset({CONTRACT}),
        strategy=frozenset({"ag2701"}),
        protective=frozenset({CONTRACT}),
        pending_order=frozenset({"cu2701"}),
    )

    await apply_snapshot(registry, snapshot, now=NOW)
    plan = await registry.plan(ACCOUNT, now=NOW)

    assert plan.sources[CONTRACT] == frozenset({POSITION, PROTECTIVE})
    assert plan.sources["ag2701"] == frozenset({STRATEGY})
    assert set(plan.contracts) == {CONTRACT, "ag2701", "cu2701"}


async def test_mark_session_down_without_sub_state_only_writes_capability() -> None:
    """会话刚重建/注册表未建立时，也要覆盖旧 capability，不能只遍历 subs。"""
    manager, redis = _manager()

    affected = await manager.mark_session_down(ACCOUNT, contracts=[CONTRACT, "cu2701"])

    assert set(affected) == {CONTRACT, "cu2701"}
    for contract in (CONTRACT, "cu2701"):
        payload = _capability(redis, contract)
        assert payload["capability"] == "session_down"
        assert payload["reason"] == "CTP_SESSION_UNAVAILABLE"
    assert f"{PREFIX}:md:ctp:subs:{ACCOUNT}" not in redis.hashes


async def test_on_tick_with_old_session_epoch_is_rejected() -> None:
    """down 后残留 TICK（旧 epoch）不得把 capability 写回 verified。"""
    manager, redis = _manager()
    await manager.request_subscribe(ACCOUNT, [CONTRACT], reason="POSITION", now=NOW)
    await manager.on_tick(ACCOUNT, CONTRACT, now=NOW)
    await manager.mark_session_down(ACCOUNT, epoch=1, now=NOW)

    accepted = await manager.on_tick(ACCOUNT, CONTRACT, epoch=0, now=NOW)

    assert accepted is False
    status = await manager.state(ACCOUNT, CONTRACT)
    assert status is not None
    assert status.capability.value == "session_down"
    assert _capability(redis)["capability"] == "session_down"


async def test_on_tick_with_current_epoch_is_accepted() -> None:
    """新会话首 tick（epoch 一致）才允许恢复 verified。"""
    manager, _redis = _manager()
    await manager.request_subscribe(ACCOUNT, [CONTRACT], reason="POSITION", now=NOW)
    await manager.mark_session_down(ACCOUNT, epoch=1, now=NOW)

    accepted = await manager.on_tick(ACCOUNT, CONTRACT, epoch=1, now=NOW)

    assert accepted is True
    status = await manager.state(ACCOUNT, CONTRACT)
    assert status is not None
    assert status.capability.value == "verified"


async def test_reset_session_writes_session_down_capability() -> None:
    """reset_session 不能只删 subs：旧 verified 必须同步失效。"""
    manager, redis = _manager()
    await manager.request_subscribe(ACCOUNT, [CONTRACT], reason="POSITION", now=NOW)
    await manager.on_tick(ACCOUNT, CONTRACT, now=NOW)
    assert _capability(redis)["capability"] == "verified"

    await manager.reset_session(ACCOUNT, contracts=[CONTRACT, "cu2701"], now=NOW)

    assert await manager.state(ACCOUNT, CONTRACT) is None
    for contract in (CONTRACT, "cu2701"):
        payload = _capability(redis, contract)
        assert payload["capability"] == "session_down"
        assert payload["reason"] == "CTP_SESSION_UNAVAILABLE"


async def test_mark_unsubscribed_syncs_capability_unknown() -> None:
    """退订后 capability 键必须回到 unknown/unsubscribed，不能残留 verified。"""
    manager, redis = _manager()
    await manager.request_subscribe(ACCOUNT, [CONTRACT], reason="POSITION", now=NOW)
    await manager.on_tick(ACCOUNT, CONTRACT, now=NOW)

    await manager.mark_unsubscribed(ACCOUNT, CONTRACT, now=NOW)

    payload = _capability(redis)
    assert payload["capability"] == "unknown"
    assert payload["state"] == "unsubscribed"


# ---------------------------------------------------------------- 主力解析口径


def test_default_main_contract_prefers_tq_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C5 回归：订阅来源的主力解析必须以 TQ 快照为准，而不是陈旧本地配置。

    现场：``main_contracts.json``（2026-10-22）仍是 ag2612，真实主力已是 ag2702；
    md_gateway 用配置订阅了从未请求的 ag2612，策略实例停止后宽限期又对 ag2612
    发 REFERENCE_ZERO 退订。解析必须与 REST/trade_gateway 的
    ``main_contract_service.resolve`` 同口径（TQ 快照优先，配置兜底）。
    """
    monkeypatch.setattr(
        sm, "_tq_snapshot_main_contract", lambda symbol: "ag2702" if symbol == "ag" else ""
    )
    monkeypatch.setattr(sm, "_configured_main_contract", lambda _symbol: "ag2612")

    assert sm._default_main_contract("ag") == "ag2702"


def test_default_main_contract_falls_back_to_config_without_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无 TQ 快照（Redis 不可用/未订阅品种）时回退本地配置，保持离线可用。"""
    monkeypatch.setattr(sm, "_tq_snapshot_main_contract", lambda _symbol: "")
    monkeypatch.setattr(sm, "_configured_main_contract", lambda _symbol: "ag2612")

    assert sm._default_main_contract("ag") == "ag2612"
