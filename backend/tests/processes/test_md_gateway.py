"""md_gateway CTP 启动门：无激活交易账号必须 fail-closed（F80-A）。"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from futures_trading.processes import md_gateway as G
from futures_trading.trading.application.ctp_subscription_registry import (
    CtpSubscriptionRegistry,
    InMemorySubscriptionStore,
)
from futures_trading.trading.infrastructure.ctp.adapters import CtpConfig
from futures_trading.trading.infrastructure.ctp.ctp_session_profile import CtpSessionProfile
from futures_trading.trading.infrastructure.ctp.subscription_manager import (
    SUBSCRIBE_CHANNEL,
    UNSUBSCRIBE_CHANNEL,
    CtpDemandCollector,
    CtpSubscriptionManager,
)

# ---------------------------------------------------------------- F80-C1 协调器

_NOW = datetime(2026, 11, 13, 10, 0, 0)
_ACCOUNT = 331
_CONTRACT = "rb2701"
_PREFIX = "autotrade"


class _CoordinatorRedis:
    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.strings: dict[str, str] = {}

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
        del ex  # TTL 由 manager 断言在 Redis 侧；替身不模拟过期
        self.strings[key] = value

    async def get(self, key: str) -> str | None:
        return self.strings.get(key)

    async def delete(self, key: str) -> None:
        self.hashes.pop(key, None)
        self.strings.pop(key, None)


class _Publisher:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, channel: str, payload: dict[str, Any]) -> None:
        self.calls.append((channel, payload))


class _CoordinatorBus:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        self.calls.append((channel, payload))

    async def subscribe(self, *_channels: str) -> Any:
        if False:  # pragma: no cover - 只为让函数成为 async generator
            yield


class _CoordinatorMd:
    def __init__(self) -> None:
        self.bus = _CoordinatorBus()
        self.subscribed: list[str] = []
        self.unsubscribed: list[str] = []
        self.listeners: dict[str, Any] = {}
        self.ready = True

    @property
    def subscribed_contracts(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(self.subscribed))

    def subscribe_contracts(self, contracts: list[str]) -> list[str]:
        self.subscribed.extend(contracts)
        return contracts

    def unsubscribe_contracts(self, contracts: list[str]) -> list[str]:
        self.unsubscribed.extend(contracts)
        return contracts

    def set_listeners(
        self, *, tick: Any = None, subscription: Any = None, session: Any = None
    ) -> None:
        self.listeners = {"tick": tick, "subscription": subscription, "session": session}


class _SourceReader:
    def __init__(self) -> None:
        self.fail = False
        self.active: frozenset[int] = frozenset({_ACCOUNT})
        self.position: frozenset[str] = frozenset({_CONTRACT})
        self.strategy: frozenset[str] = frozenset()
        self.protective: frozenset[str] = frozenset()
        self.pending: frozenset[str] = frozenset()

    async def active_account_ids(self) -> frozenset[int]:
        if self.fail:
            raise RuntimeError("db down")
        return self.active

    async def broker_position_contracts(self, _account_id: int) -> frozenset[str]:
        if self.fail:
            raise RuntimeError("redis down")
        return self.position

    async def local_position_contracts(self, _account_id: int) -> frozenset[str]:
        return frozenset()

    async def strategy_contracts(self, _account_id: int) -> frozenset[str]:
        return self.strategy

    async def protective_contracts(self, _account_id: int) -> frozenset[str]:
        return self.protective

    async def pending_order_contracts(self, _account_id: int) -> frozenset[str]:
        return self.pending


def _coordinator(
    reader: _SourceReader | None = None,
    *,
    grace: int = 300,
    bootstrap: tuple[str, ...] = (),
) -> tuple[Any, _CoordinatorMd, _CoordinatorRedis, CtpSubscriptionRegistry]:
    md = _CoordinatorMd()
    redis = _CoordinatorRedis()
    publisher = _Publisher()
    registry = CtpSubscriptionRegistry(
        InMemorySubscriptionStore(), grace_seconds=grace, now=lambda: _NOW
    )
    manager = CtpSubscriptionManager(
        redis,
        served_account_id=_ACCOUNT,
        publish=publisher,
        prefix=_PREFIX,
        now=lambda: _NOW,
        trading_window=lambda _contracts: True,
    )
    coordinator = G._SubscriptionCoordinator(  # noqa: SLF001 - 被测协调器
        account_id=_ACCOUNT,
        registry=registry,
        manager=manager,
        collector=CtpDemandCollector(reader or _SourceReader()),
        market_data=md,
        bootstrap_contracts=bootstrap,
        interval_seconds=15,
        now=lambda: _NOW,
    )
    return coordinator, md, redis, registry


async def test_coordinator_subscribes_position_strategy_protective() -> None:
    """C1-1：持仓/策略/保护单并集进入 want 并发起订阅。"""
    reader = _SourceReader()
    reader.strategy = frozenset({"ag2701"})
    reader.protective = frozenset({"cu2701"})
    coordinator, md, redis, _registry = _coordinator(reader)

    await coordinator.sync_once(now=_NOW)

    assert md.subscribed == ["ag2701", "cu2701", _CONTRACT]
    want = await _registry.want_contracts(_ACCOUNT)
    assert set(want) == {"ag2701", "cu2701", _CONTRACT}
    assert want[_CONTRACT] == frozenset({"POSITION"})


async def test_coordinator_repeated_sync_is_idempotent() -> None:
    """重复同步不重复订阅（manager pending 状态幂等）。"""
    coordinator, md, _redis, _registry = _coordinator()

    await coordinator.sync_once(now=_NOW)
    await coordinator.sync_once(now=_NOW + timedelta(seconds=15))

    assert md.subscribed == [_CONTRACT]


async def test_coordinator_unsubscribes_only_after_grace() -> None:
    """C1-2：引用归零宽限内不退订，到期后才退订并删除 want 条目。"""
    reader = _SourceReader()
    coordinator, md, _redis, registry = _coordinator(reader)
    await coordinator.sync_once(now=_NOW)

    reader.position = frozenset()
    await coordinator.sync_once(now=_NOW)
    assert md.unsubscribed == []

    await coordinator.sync_once(now=_NOW + timedelta(seconds=301))
    assert md.unsubscribed == [_CONTRACT]

    # 柜台确认退订后才删除注册表条目，避免重复退订
    await coordinator.on_subscription_result(_CONTRACT, "unsubscribe", True, 0, "")
    plan = await registry.plan(_ACCOUNT, now=_NOW + timedelta(seconds=302))
    assert plan.contracts == ()
    assert plan.to_unsubscribe == ()


async def test_coordinator_bootstrap_contract_is_never_unsubscribed() -> None:
    """F80-C1 回归：bootstrap（--symbols）合约常驻，不被残留空引用退订。

    现场：md_gateway 重启后注册表里 rb2701/IF2612 的空引用已过宽限，
    协调器首轮就把启动时刚订阅的 rb2701 退订，开盘后 tick/快照归零。
    """
    reader = _SourceReader()
    reader.position = frozenset({_CONTRACT, "cu2701"})
    coordinator, md, _redis, _registry = _coordinator(reader, bootstrap=(_CONTRACT,))
    await coordinator.sync_once(now=_NOW)
    assert set(md.subscribed) == {_CONTRACT, "cu2701"}

    reader.position = frozenset()
    await coordinator.sync_once(now=_NOW)
    assert md.unsubscribed == []

    await coordinator.sync_once(now=_NOW + timedelta(seconds=301))

    # 只退订引用归零的非 bootstrap 合约；bootstrap 合约继续供行情/快照。
    assert md.unsubscribed == ["cu2701"]


async def test_coordinator_subscribes_manual_view_contract() -> None:
    """MANUAL_VIEW 写入注册表后，协调器下一轮 plan 即订阅（无需 bootstrap）。"""
    reader = _SourceReader()
    reader.position = frozenset()
    coordinator, md, _redis, registry = _coordinator(reader)
    await registry.add_manual_view(_ACCOUNT, "cu2701", now=_NOW)

    await coordinator.sync_once(now=_NOW)

    assert md.subscribed == ["cu2701"]


async def test_coordinator_waits_for_worker_ready_before_applying_plan() -> None:
    """worker 未就绪时不下发订阅/退订（控制指令会被丢弃且状态不再重发）。"""
    reader = _SourceReader()
    coordinator, md, _redis, registry = _coordinator(reader)
    md.ready = False

    await coordinator.sync_once(now=_NOW)

    assert md.subscribed == []
    assert await registry.want_contracts(_ACCOUNT) == {}

    md.ready = True
    await coordinator.sync_once(now=_NOW)

    assert md.subscribed == [_CONTRACT]


async def test_coordinator_collector_failure_does_not_unsubscribe() -> None:
    """采集失败 → 不更新来源、不发退订（保护单/持仓硬保留）。"""
    reader = _SourceReader()
    coordinator, md, _redis, registry = _coordinator(reader)
    await coordinator.sync_once(now=_NOW)

    reader.fail = True
    await coordinator.sync_once(now=_NOW + timedelta(hours=2))

    assert md.unsubscribed == []
    plan = await registry.plan(_ACCOUNT, now=_NOW + timedelta(hours=2))
    assert plan.active == (_CONTRACT,)


async def test_coordinator_handle_message_rejects_other_account() -> None:
    """控制通道非本会话账号 → session_down，不发起订阅。"""
    coordinator, md, redis, _registry = _coordinator()

    await coordinator.handle_message(
        SUBSCRIBE_CHANNEL, {"account_id": 332, "contracts": [_CONTRACT], "reason": "MANUAL_VIEW"}
    )

    assert md.subscribed == []
    payload = json.loads(redis.strings[f"{_PREFIX}:md:ctp:capability:332:{_CONTRACT}"])
    assert payload["capability"] == "session_down"


async def test_coordinator_handle_message_subscribes_served_account() -> None:
    """控制通道本会话账号 → 记录状态 + 实体订阅（手动查看入口）。"""
    coordinator, md, _redis, _registry = _coordinator()

    await coordinator.handle_message(
        SUBSCRIBE_CHANNEL,
        {"account_id": _ACCOUNT, "contracts": [_CONTRACT], "reason": "MANUAL_VIEW"},
    )

    assert md.subscribed == [_CONTRACT]


async def test_coordinator_subscribe_denied_marks_denied() -> None:
    """柜台拒绝订阅 → denied（不假设权限）；退订失败 → 保留重试。"""
    coordinator, _md, redis, _registry = _coordinator()

    await coordinator.on_subscription_result(_CONTRACT, "subscribe", False, 7, "no permission")

    payload = json.loads(redis.strings[f"{_PREFIX}:md:ctp:capability:{_ACCOUNT}:{_CONTRACT}"])
    assert payload["capability"] == "denied"
    assert payload["reason"] == "CTP_PERMISSION_DENIED"


# ---------------------------------------------------------------- F80-D 账号行情窗口门控


class _SilentBus:
    async def close(self) -> None:
        pass


class _LifecycleMd:
    """只记录 subscribe/pause/resume/stop 的 CtpMarketData 替身（不启动真 worker）。"""

    def __init__(self, *, ready: bool = True) -> None:
        self.calls: list[str] = []
        self.subscribed: list[str] = []
        self.ready = ready
        self.bus = _SilentBus()

    @property
    def subscribed_contracts(self) -> tuple[str, ...]:
        return tuple(self.subscribed)

    def subscribe(self, contracts: list[str]) -> None:
        self.subscribed = list(contracts)

    async def pause(self) -> bool:
        self.calls.append("pause")
        return False

    async def resume(self) -> bool:
        self.calls.append("resume")
        return True

    async def stop(self) -> None:
        self.calls.append("stop")


async def _no_heartbeat(*_args: Any, **_kwargs: Any) -> None:
    return None


async def _no_coordinator(*_args: Any, **_kwargs: Any) -> None:
    return None


class _SleepThenCancel:
    """替换 asyncio.sleep：前 N 次立即返回，之后抛 CancelledError 结束被测循环。"""

    def __init__(self, *, allowed: int) -> None:
        self.allowed = allowed
        self.calls = 0

    async def __call__(self, _delay: float) -> None:
        self.calls += 1
        if self.calls > self.allowed:
            raise asyncio.CancelledError


def _patch_run_ctp_harness(
    monkeypatch: pytest.MonkeyPatch,
    *,
    window_open: bool,
) -> None:
    monkeypatch.setattr(G, "_heartbeat", _no_heartbeat)
    monkeypatch.setattr(G, "_build_coordinator", _no_coordinator)
    monkeypatch.setattr(G, "in_market_session_window", lambda *_a, **_k: window_open)


async def test_run_ctp_outside_simnow_7x24_window_does_not_start_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """窗口外（318 日盘）不 resume worker，且主动 pause；不会产生 4097 重连。"""
    md = _LifecycleMd()
    _patch_run_ctp_harness(monkeypatch, window_open=False)
    sleep = _SleepThenCancel(allowed=0)
    monkeypatch.setattr(asyncio, "sleep", sleep)

    with pytest.raises(asyncio.CancelledError):
        await G._run_ctp(md, ["rb2701"], profile=CtpSessionProfile.SIMNOW_7X24)

    assert "resume" not in md.calls
    assert "pause" in md.calls
    assert md.calls[-1] == "stop"


async def test_run_ctp_inside_window_resumes_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """窗口内正常拉起 worker（331 STANDARD 日盘）。"""
    md = _LifecycleMd()
    _patch_run_ctp_harness(monkeypatch, window_open=True)
    sleep = _SleepThenCancel(allowed=0)
    monkeypatch.setattr(asyncio, "sleep", sleep)

    with pytest.raises(asyncio.CancelledError):
        await G._run_ctp(md, ["rb2701"], profile=CtpSessionProfile.STANDARD)

    assert md.calls[0] == "resume"
    assert "pause" not in md.calls
    assert md.calls[-1] == "stop"


async def test_run_ctp_resumes_after_window_reopens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """窗口关闭 → pause；60s 复查发现恢复 → resume（worker 按 _subscribed 重订）。"""
    md = _LifecycleMd()
    windows = [False, True]
    monkeypatch.setattr(G, "_heartbeat", _no_heartbeat)
    monkeypatch.setattr(G, "_build_coordinator", _no_coordinator)
    monkeypatch.setattr(
        G,
        "in_market_session_window",
        lambda *_a, **_k: windows.pop(0) if windows else True,
    )
    sleep = _SleepThenCancel(allowed=1)
    monkeypatch.setattr(asyncio, "sleep", sleep)

    with pytest.raises(asyncio.CancelledError):
        await G._run_ctp(md, ["rb2701"], profile=CtpSessionProfile.SIMNOW_7X24)

    assert md.calls == ["pause", "resume", "stop"]
    assert sleep.calls >= 2


async def test_gate_window_uses_dynamic_want_without_bootstrap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无 bootstrap 时夜盘窗口按注册表 want 判定：手动查看 cu 能拉起 worker。"""
    md = _LifecycleMd()
    supervisor = G._MdSessionSupervisor(  # noqa: SLF001 - 被测类
        bootstrap_contracts=(),
        max_accounts=1,
        runtime_provider=None,
        market_factory=lambda *_a, **_k: md,
        coordinator_factory=_no_coordinator,
        config_factory=lambda item: CtpConfig(
            account_id=int(item["account_id"]),
            user_id="u",
            md_front="tcp://md",
            flow_dir="/tmp/futures_ctp_md/test",
        ),
    )
    assert await supervisor.start_session({"account_id": _ACCOUNT, "is_active": True})
    assert md.subscribed == []  # 无 bootstrap：不预订阅任何合约

    registry = CtpSubscriptionRegistry(InMemorySubscriptionStore(), now=lambda: _NOW)
    await registry.add_manual_view(_ACCOUNT, "cu2701", now=_NOW)
    session = supervisor.sessions[_ACCOUNT]
    session.coordinator = SimpleNamespace(registry=registry)  # type: ignore[assignment]

    monkeypatch.setattr(
        G,
        "in_market_session_window",
        lambda _profile, contracts: "cu2701" in set(contracts),
    )

    await supervisor.gate_windows()

    assert "resume" in md.calls
    assert "pause" not in md.calls


async def test_apply_session_state_marks_down_and_reprobes_on_up() -> None:
    """F80 §8.4：行情 DISCONNECTED/READY 必须改写 capability，读端 fail-closed。"""
    redis = _CoordinatorRedis()
    publisher = _Publisher()
    manager = CtpSubscriptionManager(
        redis,
        served_account_id=_ACCOUNT,
        publish=publisher,
        prefix=_PREFIX,
        now=lambda: _NOW,
        trading_window=lambda _contracts: True,
    )
    await manager.request_subscribe(_ACCOUNT, [_CONTRACT], reason="POSITION", now=_NOW)
    await manager.on_tick(_ACCOUNT, _CONTRACT, now=_NOW)

    await G._apply_session_state(manager, _ACCOUNT, "down")  # noqa: SLF001
    down = await manager.state(_ACCOUNT, _CONTRACT)
    assert down is not None
    assert down.capability.value == "session_down"
    assert json.loads(
        redis.strings[f"{_PREFIX}:md:ctp:capability:{_ACCOUNT}:{_CONTRACT}"]
    )["capability"] == "session_down"

    await G._apply_session_state(manager, _ACCOUNT, "up")  # noqa: SLF001
    up = await manager.state(_ACCOUNT, _CONTRACT)
    assert up is not None
    assert up.state.value == "pending"
    assert up.capability.value == "unknown"
    assert up.first_tick_deadline == _NOW + timedelta(seconds=15)


async def test_apply_session_state_down_covers_subscribed_contracts_without_state() -> None:
    """worker 崩溃/pause 时用当前订阅集合覆盖 capability，即使 subs 状态未建立。"""
    redis = _CoordinatorRedis()
    manager = CtpSubscriptionManager(
        redis,
        served_account_id=_ACCOUNT,
        publish=_Publisher(),
        prefix=_PREFIX,
        now=lambda: _NOW,
        trading_window=lambda _contracts: True,
    )

    affected = await G._apply_session_state(  # noqa: SLF001
        manager,
        _ACCOUNT,
        "down",
        contracts=(_CONTRACT, "cu2701"),
    )

    assert set(affected) == {_CONTRACT, "cu2701"}
    for contract in (_CONTRACT, "cu2701"):
        payload = json.loads(
            redis.strings[f"{_PREFIX}:md:ctp:capability:{_ACCOUNT}:{contract}"]
        )
        assert payload["capability"] == "session_down"
        assert payload["reason"] == "CTP_SESSION_UNAVAILABLE"
    # 只为 capability 失效，不伪造 /md:ctp:subs 订阅状态。
    assert f"{_PREFIX}:md:ctp:subs:{_ACCOUNT}" not in redis.hashes


async def test_unsubscribed_registry_residue_is_cleaned_without_ctp_unsubscribe() -> None:
    """注册表残留但 CTP 会话未订阅：不发 CTP 退订、直接标记已退订并清 want。"""
    reader = _SourceReader()
    coordinator, md, _redis, registry = _coordinator(reader, bootstrap=(_CONTRACT,))
    await coordinator.sync_once(now=_NOW)

    # 模拟上一会话残留 IF2612：引用早已归零且过宽限，但当前 _subscribed 没有它。
    await registry.update_source(
        _ACCOUNT, "POSITION", ["IF2612"], now=_NOW - timedelta(seconds=301)
    )
    await registry.update_source(
        _ACCOUNT, "POSITION", [], now=_NOW - timedelta(seconds=301)
    )
    await registry.update_source(_ACCOUNT, "POSITION", [_CONTRACT], now=_NOW)

    await coordinator.sync_once(now=_NOW)

    assert "IF2612" not in md.subscribed
    assert md.unsubscribed == []  # 不向 CTP 发无效退订
    status = await coordinator._manager.state(_ACCOUNT, "IF2612")  # noqa: SLF001
    assert status is not None
    assert status.state.value == "unsubscribed"
    assert "IF2612" not in await registry.want_contracts(_ACCOUNT)

    # 不再每 30s 重发：后续两轮仍是 unsubscribed，且没有实体退订调用。
    await coordinator.sync_once(now=_NOW + timedelta(seconds=30))
    await coordinator.sync_once(now=_NOW + timedelta(seconds=60))
    later = await coordinator._manager.state(_ACCOUNT, "IF2612")  # noqa: SLF001
    assert later is not None
    assert later.state.value == "unsubscribed"
    assert md.unsubscribed == []


async def test_manual_view_expiry_unsubscribes_only_requested_contract() -> None:
    """C5 回归：MANUAL_VIEW 过期只退订被请求的手动查看合约。

    现场：手动查看 ag2702（真实主力）过期时，md_gateway 同时对 ag2612 发
    REFERENCE_ZERO 退订——ag2612 来自陈旧配置解析的策略来源，从未被本次
    MANUAL_VIEW 请求。这里断言过期流程不产生未请求合约的订阅/退订。
    """
    reader = _SourceReader()
    reader.position = frozenset()
    coordinator, md, _redis, registry = _coordinator(reader)
    await registry.add_manual_view(_ACCOUNT, "ag2702", now=_NOW)
    await coordinator.sync_once(now=_NOW)
    assert md.subscribed == ["ag2702"]

    # TTL 60s 到期 → 宽限期（300s）内保持订阅，不立即退订。
    await coordinator.sync_once(now=_NOW + timedelta(seconds=61))
    assert md.unsubscribed == []

    # 宽限到期：只退订手动查看的 ag2702，绝不出现未被请求的 ag2612。
    await coordinator.sync_once(now=_NOW + timedelta(seconds=361))
    assert md.unsubscribed == ["ag2702"]
    assert "ag2612" not in md.subscribed
    assert "ag2612" not in md.unsubscribed

    # 成功退订回执（error_id=0）清空注册表，不再重试。
    await coordinator.on_subscription_result("ag2702", "unsubscribe", True, 0, "CTP:No Error")
    assert await registry.want_contracts(_ACCOUNT) == {}


async def test_subscribed_contract_still_goes_through_ctp_unsubscribe() -> None:
    """真正已订阅的合约仍发 CTP 退订，等 UNSUBSCRIBE_RESULT 再 ack。"""
    reader = _SourceReader()
    coordinator, md, _redis, registry = _coordinator(reader)
    await coordinator.sync_once(now=_NOW)
    assert md.subscribed == [_CONTRACT]

    reader.position = frozenset()
    await coordinator.sync_once(now=_NOW)
    assert md.unsubscribed == []

    await coordinator.sync_once(now=_NOW + timedelta(seconds=301))

    assert md.unsubscribed == [_CONTRACT]
    status = await coordinator._manager.state(_ACCOUNT, _CONTRACT)  # noqa: SLF001
    assert status is not None
    assert status.state.value == "pending_unsub"

    # 柜台结果回来后才清注册表
    await coordinator.on_subscription_result(_CONTRACT, "unsubscribe", True, 0, "")
    assert await registry.want_contracts(_ACCOUNT) == {}


async def test_control_unsubscribe_for_unsubscribed_contract_is_cleaned_locally() -> None:
    """控制通道退订未实际订阅合约：本地清理，不标记 pending_unsub。"""
    reader = _SourceReader()
    coordinator, md, _redis, registry = _coordinator(reader, bootstrap=(_CONTRACT,))
    await coordinator.sync_once(now=_NOW)
    await registry.update_source(_ACCOUNT, "PROTECTIVE", ["IF2612"], now=_NOW)
    await registry.update_source(_ACCOUNT, "PROTECTIVE", [], now=_NOW)

    await coordinator.handle_message(
        UNSUBSCRIBE_CHANNEL,
        {"account_id": _ACCOUNT, "contracts": ["IF2612"], "reason": "MANUAL"},
    )

    assert md.unsubscribed == []
    status = await coordinator._manager.state(_ACCOUNT, "IF2612")  # noqa: SLF001
    assert status is not None
    assert status.state.value == "unsubscribed"
    assert "IF2612" not in await registry.want_contracts(_ACCOUNT)


# ---------------------------------------------------------------- max_runtime 有效行情时间


class _InfoRecorder:
    def __init__(self) -> None:
        self.infos: list[str] = []

    def info(self, msg: str, *args: Any, **_kwargs: Any) -> None:
        self.infos.append(msg % args if args else msg)

    def warning(self, _msg: str, *_args: Any, **_kwargs: Any) -> None:
        pass

    def error(self, _msg: str, *_args: Any, **_kwargs: Any) -> None:
        pass


class _StepClock:
    """每次调用返回递增的假时钟（默认每轮 +60s），驱动 active time 累计。"""

    def __init__(self, step: float = 60.0) -> None:
        self._value = 0.0
        self._step = step
        self.calls = 0

    def __call__(self) -> float:
        current = self._value
        self._value += self._step
        self.calls += 1
        return current


def _run_harness(
    md: _LifecycleMd,
    *,
    clock: _StepClock,
) -> G._MdSessionSupervisor:  # noqa: SLF001 - 被测类
    supervisor = G._MdSessionSupervisor(  # noqa: SLF001
        bootstrap_contracts=["rb2701"],
        max_accounts=1,
        interval_seconds=60,
        runtime_provider=None,
        clock=clock,
    )
    supervisor.sessions[_ACCOUNT] = G._MdAccountSession(  # noqa: SLF001
        account_id=_ACCOUNT,
        profile=CtpSessionProfile.STANDARD,
        market_data=md,
        coordinator=None,
        contracts=("rb2701",),
    )
    return supervisor


def test_runtime_state_requires_open_window_and_ready_session() -> None:
    """active time 判定：窗口打开 + 已启动且 ready，缺一不累计。"""
    md = _LifecycleMd(ready=True)
    session = G._MdAccountSession(  # noqa: SLF001
        account_id=_ACCOUNT,
        profile=CtpSessionProfile.STANDARD,
        market_data=md,
        coordinator=None,
        contracts=("rb2701",),
        worker_started=True,
        last_window_open=True,
    )
    supervisor = G._MdSessionSupervisor(runtime_provider=None)  # noqa: SLF001
    supervisor.sessions[_ACCOUNT] = session

    assert supervisor._runtime_state() == (True, True)  # noqa: SLF001

    session.last_window_open = False
    assert supervisor._runtime_state() == (False, True)  # noqa: SLF001

    md.ready = False
    assert supervisor._runtime_state() == (False, False)  # noqa: SLF001

    # fake market_data 没有 ready 属性时按 False，不直接崩溃。
    session.last_window_open = True
    del md.ready
    assert supervisor._runtime_state() == (True, False)  # noqa: SLF001


async def test_active_time_does_not_exit_while_window_stays_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """窗口打开且 ready：到阈值只置 restart_due，不立即退出。"""
    md = _LifecycleMd(ready=True)
    _patch_run_ctp_harness(monkeypatch, window_open=True)
    monkeypatch.setenv("CTP_MD_SESSION_GATE", "1")
    recorder = _InfoRecorder()
    monkeypatch.setattr(G, "logger", recorder)
    supervisor = _run_harness(md, clock=_StepClock())
    sleep = _SleepThenCancel(allowed=2)
    monkeypatch.setattr(asyncio, "sleep", sleep)

    with pytest.raises(asyncio.CancelledError):
        await supervisor.run(max_runtime_minutes=1)

    assert sleep.calls == 3  # 到期后仍在循环，靠测试取消才结束
    assert any("等待全部行情窗口关闭" in message for message in recorder.infos)
    assert not any("行情窗口已关闭" in message for message in recorder.infos)


async def test_active_time_exits_only_after_window_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """已到期但窗口仍开不退出；窗口关闭后才退出并打印累计分钟数。"""
    md = _LifecycleMd(ready=True)
    windows = [True, True, False]
    monkeypatch.setattr(G, "_heartbeat", _no_heartbeat)
    monkeypatch.setattr(G, "_build_coordinator", _no_coordinator)
    monkeypatch.setattr(
        G,
        "in_market_session_window",
        lambda *_a, **_k: windows.pop(0) if windows else False,
    )
    monkeypatch.setenv("CTP_MD_SESSION_GATE", "1")
    recorder = _InfoRecorder()
    monkeypatch.setattr(G, "logger", recorder)
    supervisor = _run_harness(md, clock=_StepClock())
    monkeypatch.setattr(asyncio, "sleep", _SleepThenCancel(allowed=10))

    await supervisor.run(max_runtime_minutes=1)

    assert any("行情窗口已关闭" in message for message in recorder.infos)
    assert any("累计有效行情 1.0 分钟" in message for message in recorder.infos)


async def test_no_active_time_outside_window_never_exits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """窗口关闭（周末/节假日）：不累计 active time，进程可以一直运行。"""
    md = _LifecycleMd(ready=True)
    _patch_run_ctp_harness(monkeypatch, window_open=False)
    monkeypatch.setenv("CTP_MD_SESSION_GATE", "1")
    recorder = _InfoRecorder()
    monkeypatch.setattr(G, "logger", recorder)
    supervisor = _run_harness(md, clock=_StepClock(step=600))
    sleep = _SleepThenCancel(allowed=4)
    monkeypatch.setattr(asyncio, "sleep", sleep)

    with pytest.raises(asyncio.CancelledError):
        await supervisor.run(max_runtime_minutes=1)

    assert sleep.calls == 5
    assert not any("主动退出" in message for message in recorder.infos)


async def test_no_active_time_when_session_not_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """窗口打开但登录未就绪（节假日 CTP 登录失败）：不计有效行情时间。"""
    md = _LifecycleMd(ready=False)
    _patch_run_ctp_harness(monkeypatch, window_open=True)
    monkeypatch.setenv("CTP_MD_SESSION_GATE", "1")
    recorder = _InfoRecorder()
    monkeypatch.setattr(G, "logger", recorder)
    supervisor = _run_harness(md, clock=_StepClock(step=600))
    sleep = _SleepThenCancel(allowed=4)
    monkeypatch.setattr(asyncio, "sleep", sleep)

    with pytest.raises(asyncio.CancelledError):
        await supervisor.run(max_runtime_minutes=1)

    assert sleep.calls == 5
    assert not any("主动退出" in message for message in recorder.infos)


async def test_zero_max_runtime_never_exits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """max_runtime=0：完全不自动退出（窗口开也不累计/不退出）。"""
    md = _LifecycleMd(ready=True)
    _patch_run_ctp_harness(monkeypatch, window_open=True)
    monkeypatch.setenv("CTP_MD_SESSION_GATE", "1")
    recorder = _InfoRecorder()
    monkeypatch.setattr(G, "logger", recorder)
    supervisor = _run_harness(md, clock=_StepClock(step=600))
    sleep = _SleepThenCancel(allowed=4)
    monkeypatch.setattr(asyncio, "sleep", sleep)

    with pytest.raises(asyncio.CancelledError):
        await supervisor.run(max_runtime_minutes=0)

    assert sleep.calls == 5
    assert not any("主动退出" in message for message in recorder.infos)


async def test_gate_disabled_falls_back_to_wall_clock_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CTP_MD_SESSION_GATE=0：无法可靠判断窗口，按 wall-clock 到点退出。"""
    md = _LifecycleMd(ready=False)
    _patch_run_ctp_harness(monkeypatch, window_open=False)
    monkeypatch.setenv("CTP_MD_SESSION_GATE", "0")
    recorder = _InfoRecorder()
    monkeypatch.setattr(G, "logger", recorder)
    supervisor = _run_harness(md, clock=_StepClock())

    await supervisor.run(max_runtime_minutes=1)

    assert any("wall-clock" in message for message in recorder.infos)


class _FirstTickPipeline:
    """bar_pipeline 健康替身：只表达 first_tick_ok / 读取异常。"""

    def __init__(self, *, first_tick_ok: bool, fail: bool = False) -> None:
        self._first_tick_ok = first_tick_ok
        self._fail = fail

    def health_payload(self) -> dict[str, Any]:
        if self._fail:
            raise RuntimeError("health unavailable")
        return {"first_tick_ok": self._first_tick_ok}


def test_runtime_state_prefers_first_tick_over_login_ready() -> None:
    """登录 ready 但当前会话未收到 tick：不算有效行情，不累计 active time。"""
    md = _LifecycleMd(ready=True)
    session = G._MdAccountSession(  # noqa: SLF001
        account_id=_ACCOUNT,
        profile=CtpSessionProfile.STANDARD,
        market_data=md,
        coordinator=None,
        contracts=("rb2701",),
        worker_started=True,
        last_window_open=True,
    )
    supervisor = G._MdSessionSupervisor(runtime_provider=None)  # noqa: SLF001
    supervisor.sessions[_ACCOUNT] = session

    # worker 已登录（ready=True）但首 tick 未到：节假日窗口内也不累计。
    session.coordinator = SimpleNamespace(  # type: ignore[assignment]
        bar_pipeline=_FirstTickPipeline(first_tick_ok=False)
    )
    assert supervisor._runtime_state() == (True, False)  # noqa: SLF001

    # 收到首 tick 后才是有效行情。
    session.coordinator = SimpleNamespace(  # type: ignore[assignment]
        bar_pipeline=_FirstTickPipeline(first_tick_ok=True)
    )
    assert supervisor._runtime_state() == (True, True)  # noqa: SLF001

    # health_payload 异常按 false，不拖垮主循环。
    session.coordinator = SimpleNamespace(  # type: ignore[assignment]
        bar_pipeline=_FirstTickPipeline(first_tick_ok=True, fail=True)
    )
    assert supervisor._runtime_state() == (True, False)  # noqa: SLF001

    # worker 未启动时即使首 tick 为真也不算。
    session.coordinator = SimpleNamespace(  # type: ignore[assignment]
        bar_pipeline=_FirstTickPipeline(first_tick_ok=True)
    )
    session.worker_started = False
    assert supervisor._runtime_state() == (True, False)  # noqa: SLF001


# ---------------------------------------------------------------- REDIS-P1 心跳/看门狗


class _FakeHeartbeatRedis:
    """记录 set 调用的假 Redis：前 N 次抛 ConnectionError 模拟停机。"""

    def __init__(self, *, fail_times: int = 0) -> None:
        self.fail_times = fail_times
        self.set_calls = 0
        self.written: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.set_calls += 1
        if self.set_calls <= self.fail_times:
            raise ConnectionError("redis down")
        self.written[key] = value
        if ex is not None:
            self.ttls[key] = ex

    async def close(self) -> None:
        return None


class _StopAfter:
    """替换 asyncio.sleep：允许 N 次后抛 CancelledError 结束被测循环。"""

    def __init__(self, allowed: int) -> None:
        self.remaining = allowed

    async def __call__(self, _delay: float) -> None:
        if self.remaining <= 0:
            raise asyncio.CancelledError
        self.remaining -= 1


async def test_heartbeat_survives_redis_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """REDIS-P1 根因：Redis 写失败不能杀死心跳；恢复后必须继续写。"""
    client = _FakeHeartbeatRedis(fail_times=2)
    monkeypatch.setattr("redis.asyncio.from_url", lambda *_a, **_k: client)
    monkeypatch.setattr(asyncio, "sleep", _StopAfter(allowed=3))

    with pytest.raises(asyncio.CancelledError):
        await G._heartbeat()

    # 前两次失败后仍活到第三次并成功写入（不再是首个异常即退出 task）。
    assert client.set_calls >= 3
    assert client.written
    assert all(ttl == G._HEARTBEAT_TTL_SECONDS for ttl in client.ttls.values())


async def test_heartbeat_exits_when_main_loop_stalls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """主循环停滞超阈值：不写心跳、os._exit(1) 交给容器 restart 自愈。"""
    client = _FakeHeartbeatRedis()
    monkeypatch.setattr("redis.asyncio.from_url", lambda *_a, **_k: client)
    exit_codes: list[int] = []

    def _fake_exit(code: int) -> None:
        exit_codes.append(code)
        raise SystemExit(code)

    monkeypatch.setattr(G.os, "_exit", _fake_exit)

    with pytest.raises(SystemExit):
        await G._heartbeat(progress=lambda: -1e9, stall_timeout_seconds=1.0)

    assert exit_codes == [1]
    assert client.set_calls == 0  # 卡死时不再伪装健康


def test_stall_timeout_env_override_and_invalid_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """看门狗阈值可由环境变量调整；非法值回退默认，不阻塞启动。"""
    monkeypatch.setenv("MD_GATEWAY_STALL_TIMEOUT_SECONDS", "42")
    supervisor = G._MdSessionSupervisor(runtime_provider=None)  # noqa: SLF001
    assert supervisor._stall_timeout == 42.0  # noqa: SLF001

    monkeypatch.setenv("MD_GATEWAY_STALL_TIMEOUT_SECONDS", "not-a-number")
    supervisor = G._MdSessionSupervisor(runtime_provider=None)  # noqa: SLF001
    assert supervisor._stall_timeout == G._DEFAULT_STALL_TIMEOUT_SECONDS  # noqa: SLF001
