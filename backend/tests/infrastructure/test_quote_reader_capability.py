"""F80-C1 capability 与 reader 的可选对接。

默认不注入 ``capability_client`` 时行为必须与 F80-B 完全一致；显式注入后
只用于细化 ``quote_unavailable`` 原因/填充 ``capability``，绝不改价格来源。
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest

from futures_trading.trading.infrastructure.market_data import (
    QuotePurpose,
    QuoteQuality,
    QuoteSnapshotReader,
    QuoteUnavailableReason,
)

NOW = datetime(2026, 11, 13, 10, 0, 0)
CLOSED_NOW = datetime(2026, 11, 13, 15, 30, 0)
PREFIX = "autotrade"
ACCOUNT = 331
CONTRACT = "rb2701"


class _SnapshotRedis:
    def __init__(self, payload: dict[str, Any] | None) -> None:
        self.payload = payload
        self.reads: list[str] = []

    def get(self, key: str) -> Any:
        self.reads.append(key)
        return json.dumps(self.payload) if self.payload is not None else None

    async def aget(self, key: str) -> Any:
        self.reads.append(key)
        return json.dumps(self.payload) if self.payload is not None else None


class _CapabilityRedis:
    def __init__(
        self,
        *,
        capability: str,
        state: str = "pending",
        reason: str | None = None,
        error: Exception | None = None,
    ) -> None:
        self.capability = capability
        self.state = state
        self.reason = reason
        self.error = error
        self.reads: list[str] = []

    def _raw(self) -> str:
        return json.dumps(
            {
                "capability": self.capability,
                "state": self.state,
                "reason": self.reason,
                "checked_at": NOW.isoformat(),
            }
        )

    def get(self, key: str) -> Any:
        self.reads.append(key)
        if self.error is not None:
            raise self.error
        return self._raw()

    async def aget(self, key: str) -> Any:
        return self.get(key)

    async def get_async(self, key: str) -> Any:  # pragma: no cover - 仅同步测试用
        return self.get(key)


class _AsyncSnapshotRedis:
    def __init__(self, payload: dict[str, Any] | None) -> None:
        self.payload = payload
        self.reads: list[str] = []

    async def get(self, key: str) -> Any:
        self.reads.append(key)
        return json.dumps(self.payload) if self.payload is not None else None


class _AsyncCapabilityRedis(_CapabilityRedis):
    async def get(self, key: str) -> Any:  # type: ignore[override]
        self.reads.append(key)
        if self.error is not None:
            raise self.error
        return self._raw()


def _snapshot_reader(
    *,
    capability: _CapabilityRedis | None,
    snapshot: dict[str, Any] | None = None,
) -> QuoteSnapshotReader:
    reader = QuoteSnapshotReader(
        prefix=PREFIX,
        sync_client=_SnapshotRedis(snapshot),
        capability_client=capability,
    )
    return reader


def _read(reader: QuoteSnapshotReader) -> Any:
    return reader.read_sync(
        environment="LIVE",
        account_id=ACCOUNT,
        symbol="rb",
        contract=CONTRACT,
        now=NOW,
    )


def test_without_capability_keeps_f80_b_reason() -> None:
    """未注入 capability：LIVE 无快照仍是 CTP_NO_TICK，读取 key 不变。"""
    snapshot_redis = _SnapshotRedis(None)
    reader = QuoteSnapshotReader(prefix=PREFIX, sync_client=snapshot_redis)

    snapshot = _read(reader)

    assert snapshot.quality is QuoteQuality.UNAVAILABLE
    assert snapshot.reason is QuoteUnavailableReason.CTP_NO_TICK
    assert snapshot.capability is None
    assert snapshot_redis.reads == [f"{PREFIX}:md:ctp:last:{ACCOUNT}:{CONTRACT}"]


def test_capability_denied_maps_permission_denied() -> None:
    """柜台拒绝订阅 → CTP_PERMISSION_DENIED；不返回任何价格。"""
    capability = _CapabilityRedis(capability="denied", state="denied", reason="CTP_PERMISSION_DENIED")
    reader = _snapshot_reader(capability=capability)

    snapshot = _read(reader)

    assert snapshot.available is False
    assert snapshot.reason is QuoteUnavailableReason.CTP_PERMISSION_DENIED
    assert snapshot.capability == "denied"
    assert snapshot.last is None
    assert capability.reads == [f"{PREFIX}:md:ctp:capability:{ACCOUNT}:{CONTRACT}"]


def test_capability_session_down_maps_session_unavailable() -> None:
    """会话断线 → CTP_SESSION_UNAVAILABLE（LIVE 执行 fail-closed）。"""
    capability = _CapabilityRedis(capability="session_down", state="pending")
    reader = _snapshot_reader(capability=capability)

    snapshot = _read(reader)

    assert snapshot.reason is QuoteUnavailableReason.CTP_SESSION_UNAVAILABLE
    assert snapshot.capability == "session_down"


def test_capability_market_closed_maps_market_closed() -> None:
    """非交易时段无 tick → MARKET_CLOSED，与权限缺失区分。"""
    capability = _CapabilityRedis(capability="market_closed", state="pending")
    reader = _snapshot_reader(capability=capability)

    snapshot = _read(reader)

    assert snapshot.reason is QuoteUnavailableReason.MARKET_CLOSED
    assert snapshot.capability == "market_closed"


def test_capability_unknown_unsubscribed_maps_not_subscribed() -> None:
    """未订阅且未探测 → CTP_NOT_SUBSCRIBED（期望集合未覆盖该合约）。"""
    capability = _CapabilityRedis(capability="unknown", state="unsubscribed")
    reader = _snapshot_reader(capability=capability)

    snapshot = _read(reader)

    assert snapshot.reason is QuoteUnavailableReason.CTP_NOT_SUBSCRIBED
    assert snapshot.capability == "unknown"


def test_capability_read_failure_does_not_break_unavailable_path() -> None:
    """capability 读取异常只是附加信息失败，不掩盖主快照原因。"""
    capability = _CapabilityRedis(capability="verified", error=RuntimeError("redis down"))
    reader = _snapshot_reader(capability=capability)

    snapshot = _read(reader)

    assert snapshot.reason is QuoteUnavailableReason.CTP_NO_TICK
    assert snapshot.capability is None


def test_valid_snapshot_is_tagged_with_capability_without_changing_source() -> None:
    """有快照时 capability 只做标注；价格/盘口/来源仍来自 CTP 快照。"""
    payload = {
        "symbol": "rb",
        "contract": CONTRACT,
        "account_id": ACCOUNT,
        "source": "ctp",
        "ts": NOW.isoformat(),
        "last": "4000",
        "pre_settlement": "3900",
        "bids": [["4000", "1"]],
        "asks": [["4001", "1"]],
    }
    capability = _CapabilityRedis(capability="verified", state="subscribed")
    reader = _snapshot_reader(capability=capability, snapshot=payload)

    snapshot = _read(reader)

    assert snapshot.available is True
    assert snapshot.source == "ctp"
    assert snapshot.last == 4000
    assert snapshot.pre_settlement == 3900
    assert snapshot.capability == "verified"


@pytest.mark.parametrize("capability_name", ["market_closed", "session_down"])
def test_closed_snapshot_survives_session_capability(capability_name: str) -> None:
    """收盘后：market_closed/session_down 不得把最后 CTP 快照清成不可用。

    closed 本身不可执行（executable=False），保留它只影响展示；执行门仍会拒绝。
    """
    payload = {
        "symbol": "rb",
        "contract": CONTRACT,
        "account_id": ACCOUNT,
        "source": "ctp",
        "ts": "2026-11-13T14:59:00",
        "last": "4000",
        "pre_settlement": "3900",
        "bids": [["3999", "1"]],
        "asks": [["4001", "1"]],
    }
    capability = _CapabilityRedis(capability=capability_name, state="pending")
    reader = _snapshot_reader(capability=capability, snapshot=payload)

    snapshot = reader.read_sync(
        environment="LIVE",
        account_id=ACCOUNT,
        symbol="rb",
        contract=CONTRACT,
        purpose=QuotePurpose.DISPLAY,
        now=CLOSED_NOW,
    )

    assert snapshot.quality is QuoteQuality.CLOSED
    assert snapshot.available is True
    assert snapshot.executable is False
    assert snapshot.last == 4000
    assert snapshot.pre_settlement == 3900
    assert snapshot.capability == capability_name


def test_fresh_snapshot_with_session_down_is_unavailable() -> None:
    """会话断线优先于快照 TTL：新鲜快照也不得作为可执行行情（F80 §8.4/§13）。"""
    payload = {
        "symbol": "rb",
        "contract": CONTRACT,
        "account_id": ACCOUNT,
        "source": "ctp",
        "ts": NOW.isoformat(),
        "last": "4000",
        "pre_settlement": "3900",
        "bids": [["3999", "1"]],
        "asks": [["4001", "1"]],
    }
    capability = _CapabilityRedis(capability="session_down", state="subscribed")
    reader = _snapshot_reader(capability=capability, snapshot=payload)

    snapshot = _read(reader)

    assert snapshot.available is False
    assert snapshot.quality is QuoteQuality.UNAVAILABLE
    assert snapshot.reason is QuoteUnavailableReason.CTP_SESSION_UNAVAILABLE
    assert snapshot.capability == "session_down"
    # 不可用时不得残留旧价/旧盘口/旧 payload，读端无法误用最后一笔 tick。
    assert snapshot.last is None
    assert snapshot.pre_settlement is None
    assert snapshot.bids == ()
    assert snapshot.asks == ()
    assert snapshot.raw_payload is None


class _StateRedis:
    """manager 异步写 + reader 同步读共用同一份 capability/subs 状态。"""

    def __init__(self) -> None:
        self.strings: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}

    def get(self, key: str) -> Any:
        return self.strings.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        del ex
        self.strings[key] = value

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

    async def delete(self, key: str) -> None:
        self.hashes.pop(key, None)
        self.strings.pop(key, None)


async def test_manager_session_cycle_gates_snapshot_until_next_tick() -> None:
    """down→up 期间旧快照不可执行；首 tick verified 后才恢复（防跨会话错价）。"""
    from futures_trading.trading.infrastructure.ctp.subscription_manager import (
        CtpSubscriptionManager,
    )

    state_redis = _StateRedis()
    manager = CtpSubscriptionManager(
        state_redis,
        served_account_id=ACCOUNT,
        prefix=PREFIX,
        now=lambda: NOW,
        trading_window=lambda _contracts: True,
    )
    await manager.request_subscribe(ACCOUNT, [CONTRACT], reason="POSITION", now=NOW)
    await manager.on_tick(ACCOUNT, CONTRACT, now=NOW)

    payload = {
        "symbol": "rb",
        "contract": CONTRACT,
        "account_id": ACCOUNT,
        "source": "ctp",
        "ts": NOW.isoformat(),
        "last": "4000",
        "pre_settlement": "3900",
    }
    reader = QuoteSnapshotReader(
        prefix=PREFIX,
        sync_client=_SnapshotRedis(payload),
        capability_client=state_redis,
    )

    verified = _read(reader)
    assert verified.available is True

    await manager.mark_session_down(ACCOUNT, now=NOW)
    down = _read(reader)
    assert down.available is False
    assert down.reason is QuoteUnavailableReason.CTP_SESSION_UNAVAILABLE

    await manager.mark_session_up(ACCOUNT, now=NOW)
    waiting = _read(reader)
    assert waiting.available is False
    assert waiting.reason is QuoteUnavailableReason.CTP_SESSION_NOT_READY

    await manager.on_tick(ACCOUNT, CONTRACT, now=NOW)
    recovered = _read(reader)
    assert recovered.available is True
    assert recovered.last == 4000


def test_fresh_snapshot_with_pending_capability_is_not_executable() -> None:
    """重连 READY 后首 tick 前：pending/unknown 不得让上一会话快照可执行。"""
    payload = {
        "symbol": "rb",
        "contract": CONTRACT,
        "account_id": ACCOUNT,
        "source": "ctp",
        "ts": NOW.isoformat(),
        "last": "4000",
        "pre_settlement": "3900",
        "bids": [["3999", "1"]],
        "asks": [["4001", "1"]],
    }
    for capability, state in (("unknown", "pending"), ("pending", "pending")):
        reader = _snapshot_reader(
            capability=_CapabilityRedis(capability=capability, state=state),
            snapshot=payload,
        )

        snapshot = _read(reader)

        assert snapshot.available is False
        assert snapshot.quality is QuoteQuality.UNAVAILABLE
        assert snapshot.reason is QuoteUnavailableReason.CTP_SESSION_NOT_READY
        assert snapshot.last is None
        assert snapshot.raw_payload is None


def test_fresh_snapshot_becomes_available_only_after_verified() -> None:
    """会话 down→up 后旧快照不可用；首 tick 置 verified 才恢复可执行。"""
    payload = {
        "symbol": "rb",
        "contract": CONTRACT,
        "account_id": ACCOUNT,
        "source": "ctp",
        "ts": NOW.isoformat(),
        "last": "4000",
        "pre_settlement": "3900",
    }
    reader = _snapshot_reader(
        capability=_CapabilityRedis(capability="verified", state="subscribed"),
        snapshot=payload,
    )

    verified = _read(reader)
    assert verified.available is True
    assert verified.last == 4000

    pending = _snapshot_reader(
        capability=_CapabilityRedis(capability="unknown", state="pending"),
        snapshot=payload,
    )
    assert _read(pending).available is False


async def test_async_reader_also_maps_capability() -> None:
    """REST 异步路径与同步路径使用同一 capability 映射。"""
    capability = _AsyncCapabilityRedis(capability="denied", state="denied")
    reader = QuoteSnapshotReader(
        prefix=PREFIX,
        async_client=_AsyncSnapshotRedis(None),
        capability_client=capability,
    )

    snapshot = await reader.read_async(
        environment="LIVE",
        account_id=ACCOUNT,
        symbol="rb",
        contract=CONTRACT,
        now=NOW,
    )

    assert snapshot.reason is QuoteUnavailableReason.CTP_PERMISSION_DENIED
    assert snapshot.capability == "denied"


def test_verified_capability_with_pending_state_is_not_executable() -> None:
    """交叉校验：capability=verified 但 subs 非 subscribed 时也不能执行。"""
    payload = {
        "symbol": "rb",
        "contract": CONTRACT,
        "account_id": ACCOUNT,
        "source": "ctp",
        "ts": NOW.isoformat(),
        "last": "4000",
        "pre_settlement": "3900",
    }
    reader = _snapshot_reader(
        capability=_CapabilityRedis(capability="verified", state="pending"),
        snapshot=payload,
    )

    snapshot = _read(reader)

    assert snapshot.available is False
    assert snapshot.reason is QuoteUnavailableReason.CTP_SESSION_NOT_READY
    assert snapshot.last is None


async def test_reset_session_old_snapshot_unavailable_until_next_tick() -> None:
    """进程重启 reset 后首 tick 前：旧 verified 快照不得执行。"""
    from futures_trading.trading.infrastructure.ctp.subscription_manager import (
        CtpSubscriptionManager,
    )

    state_redis = _StateRedis()
    manager = CtpSubscriptionManager(
        state_redis,
        served_account_id=ACCOUNT,
        prefix=PREFIX,
        now=lambda: NOW,
        trading_window=lambda _contracts: True,
    )
    await manager.request_subscribe(ACCOUNT, [CONTRACT], reason="POSITION", now=NOW)
    await manager.on_tick(ACCOUNT, CONTRACT, now=NOW)

    payload = {
        "symbol": "rb",
        "contract": CONTRACT,
        "account_id": ACCOUNT,
        "source": "ctp",
        "ts": NOW.isoformat(),
        "last": "4000",
        "pre_settlement": "3900",
    }
    reader = QuoteSnapshotReader(
        prefix=PREFIX,
        sync_client=_SnapshotRedis(payload),
        capability_client=state_redis,
    )
    assert _read(reader).available is True

    await manager.reset_session(ACCOUNT, contracts=[CONTRACT], now=NOW)

    reset_snapshot = _read(reader)
    assert reset_snapshot.available is False
    assert reset_snapshot.reason is QuoteUnavailableReason.CTP_SESSION_UNAVAILABLE
    assert reset_snapshot.last is None

    await manager.on_tick(ACCOUNT, CONTRACT, now=NOW)
    assert _read(reader).available is True


async def test_unsubscribed_snapshot_is_not_executable() -> None:
    """退订后旧快照不可执行（capability 同步 unknown + state=unsubscribed）。"""
    from futures_trading.trading.infrastructure.ctp.subscription_manager import (
        CtpSubscriptionManager,
    )

    state_redis = _StateRedis()
    manager = CtpSubscriptionManager(
        state_redis,
        served_account_id=ACCOUNT,
        prefix=PREFIX,
        now=lambda: NOW,
        trading_window=lambda _contracts: True,
    )
    await manager.request_subscribe(ACCOUNT, [CONTRACT], reason="POSITION", now=NOW)
    await manager.on_tick(ACCOUNT, CONTRACT, now=NOW)
    await manager.mark_unsubscribed(ACCOUNT, CONTRACT, now=NOW)

    payload = {
        "symbol": "rb",
        "contract": CONTRACT,
        "account_id": ACCOUNT,
        "source": "ctp",
        "ts": NOW.isoformat(),
        "last": "4000",
        "pre_settlement": "3900",
    }
    reader = QuoteSnapshotReader(
        prefix=PREFIX,
        sync_client=_SnapshotRedis(payload),
        capability_client=state_redis,
    )

    snapshot = _read(reader)

    assert snapshot.available is False
    assert snapshot.reason is QuoteUnavailableReason.CTP_NOT_SUBSCRIBED
    assert snapshot.last is None
