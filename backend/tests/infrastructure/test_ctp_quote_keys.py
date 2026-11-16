"""F80-A 行情快照写端隔离：TQ 写 md:last，CTP 写 md:ctp:last:{account}:{contract}。

不依赖真实 CTP/Redis：用 FakeRedis 与 FakeBus 断言 key、TTL、payload 元数据与
fail-closed 行为。账号解析使用 FakeAccountService，覆盖无 active 账号、DB 失败、
account_id 非法与凭证不落日志。
"""

from __future__ import annotations

import json
import logging
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from futures_trading.processes.tq_stream import _quote_payload
from futures_trading.trading.domain.model.instrument import Instrument
from futures_trading.trading.infrastructure.ctp import adapters as A
from futures_trading.trading.infrastructure.messaging.bus import (
    QUOTE_SNAPSHOT_TTL_SECONDS,
    MessageBus,
)

# ---------------------------------------------------------------- 测试替身


class FakeRedis:
    """只实现快照读写的 Redis 替身（记录 key/TTL，不连服务）。"""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.expirations: dict[str, int | None] = {}

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.values[key] = value
        self.expirations[key] = ex

    async def get(self, key: str) -> str | None:
        return self.values.get(key)


class FakeBus:
    """行情总线替身：分别记录 TQ/CTP 快照写点，便于断言不双写。"""

    def __init__(self) -> None:
        self.ticks: list[dict[str, Any]] = []
        self.tq_snapshots: list[tuple[str, dict[str, Any]]] = []
        self.ctp_snapshots: list[tuple[int, str, dict[str, Any]]] = []

    async def publish_tick(self, payload: dict[str, Any]) -> None:
        self.ticks.append(payload)

    async def save_quote_snapshot(self, symbol: str, payload: dict[str, Any]) -> None:
        self.tq_snapshots.append((symbol, payload))

    async def save_ctp_quote_snapshot(
        self, account_id: int, contract: str, payload: dict[str, Any]
    ) -> None:
        self.ctp_snapshots.append((account_id, contract, payload))


def _instrument() -> Instrument:
    return Instrument(
        symbol="rb",
        contract="rb2601",
        name="螺纹钢",
        exchange="SHFE",
        multiplier=Decimal("10"),
        tick_size=Decimal("1"),
        margin_rate=Decimal("0.1"),
    )


def _depth_dict(contract: str = "rb2701", last: str = "3450") -> dict[str, Any]:
    return {
        "InstrumentID": contract,
        "UpdateTime": "09:00:10",
        "UpdateMillisec": 0,
        "LastPrice": last,
        "Volume": 10,
        "OpenInterest": 100,
        # F80-A3：worker 必须抓到昨结算/昨收/OHLC/均价；缺失会让 payload
        # 出现 None 而测试仍假绿。
        "PreSettlementPrice": "3400",
        "PreClosePrice": "3390",
        "OpenPrice": "3410",
        "HighestPrice": "3460",
        "LowestPrice": "3380",
        "AveragePrice": "3420",
        "BidPrice1": last,
        "BidVolume1": 1,
        "AskPrice1": last,
        "AskVolume1": 1,
    }


def _bus_with_fake_redis() -> tuple[MessageBus, FakeRedis]:
    bus = MessageBus(prefix="autotrade")
    fake = FakeRedis()
    bus._client = fake  # type: ignore[assignment]
    return bus, fake


def _account_item(
    *, account_id: Any = 331, owner_id: int | None = 1, password: str = "pw-secret"
) -> dict[str, Any]:
    return {
        "account_id": account_id,
        "owner_id": owner_id,
        "user_id": "sim-user",
        "broker_id": "9999",
        "password": password,
        "app_id": "simnow_client_test",
        "auth_code": "0000000000000000",
        "md_front": "tcp://127.0.0.1:40011",
        "trade_front": "tcp://127.0.0.1:40001",
    }


class _FakeAccountService:
    def __init__(self, configs: list[dict[str, Any]]) -> None:
        self._configs = configs

    async def active_configs(self) -> list[dict[str, Any]]:
        return self._configs


class _BoomAccountService:
    async def active_configs(self) -> list[dict[str, Any]]:
        raise RuntimeError("db down password=pw-secret")


# ---------------------------------------------------------------- key 隔离


async def test_tq_snapshot_writes_md_last_with_ttl() -> None:
    bus, redis = _bus_with_fake_redis()
    payload = {"symbol": "rb", "source": "tq", "last": "3032.0"}

    await bus.save_quote_snapshot("rb", payload)

    key = "autotrade:md:last:rb"
    assert redis.values[key] == json.dumps(payload, ensure_ascii=False)
    assert redis.expirations[key] == QUOTE_SNAPSHOT_TTL_SECONDS
    assert not any("md:ctp:last" in item for item in redis.values)


async def test_ctp_snapshot_writes_account_contract_key_with_ttl() -> None:
    bus, redis = _bus_with_fake_redis()
    payload = {"symbol": "rb", "contract": "rb2701", "account_id": 331, "source": "ctp"}

    await bus.save_ctp_quote_snapshot(331, "rb2701", payload)

    key = "autotrade:md:ctp:last:331:rb2701"
    assert redis.values[key] == json.dumps(payload, ensure_ascii=False)
    assert redis.expirations[key] == QUOTE_SNAPSHOT_TTL_SECONDS
    assert "autotrade:md:last:rb2701" not in redis.values


def test_snapshot_ttl_keeps_last_tick_across_weekend() -> None:
    """收盘 CLOSED 语义：快照 TTL 必须覆盖周末/长假到下一交易日。"""
    assert QUOTE_SNAPSHOT_TTL_SECONDS >= 3 * 24 * 3600


async def test_ctp_snapshot_does_not_overwrite_tq_snapshot() -> None:
    bus, redis = _bus_with_fake_redis()
    await bus.save_quote_snapshot("rb", {"symbol": "rb", "source": "tq", "last": "3032.0"})
    tq_raw = redis.values["autotrade:md:last:rb"]

    await bus.save_ctp_quote_snapshot(
        331, "rb2701", {"symbol": "rb", "account_id": 331, "source": "ctp", "last": "3033.0"}
    )

    assert redis.values["autotrade:md:last:rb"] == tq_raw
    assert "autotrade:md:ctp:last:331:rb2701" in redis.values


async def test_get_ctp_snapshot_is_account_scoped() -> None:
    bus, _redis = _bus_with_fake_redis()
    payload = {"symbol": "rb", "account_id": 331, "source": "ctp", "last": "3033.0"}
    await bus.save_ctp_quote_snapshot(331, "rb2701", payload)

    assert await bus.get_ctp_quote_snapshot(331, "rb2701") == payload
    assert await bus.get_ctp_quote_snapshot(332, "rb2701") is None


@pytest.mark.parametrize("account_id", [None, 0, -1, True, "331", 3.5])
async def test_ctp_snapshot_rejects_invalid_account_id(account_id: Any) -> None:
    bus, redis = _bus_with_fake_redis()

    with pytest.raises(ValueError, match="account_id"):
        await bus.save_ctp_quote_snapshot(account_id, "rb2701", {"source": "ctp"})

    assert redis.values == {}
    assert await bus.get_ctp_quote_snapshot(account_id, "rb2701") is None


@pytest.mark.parametrize("contract", [None, "", "  ", "rb:2701"])
async def test_ctp_snapshot_rejects_invalid_contract(contract: Any) -> None:
    bus, redis = _bus_with_fake_redis()

    with pytest.raises(ValueError, match="contract"):
        await bus.save_ctp_quote_snapshot(331, contract, {"source": "ctp"})

    assert redis.values == {}


# ---------------------------------------------------------------- 适配器写端


async def test_ctp_market_data_writes_account_scoped_snapshot_only() -> None:
    bus = FakeBus()
    md = A.CtpMarketData(A.CtpConfig(account_id=331), bus, {"rb": _instrument()})
    md.subscribe(["rb"])

    await md._on_tick(_depth_dict("rb2701", "3450"))

    assert bus.tq_snapshots == []
    assert len(bus.ctp_snapshots) == 1
    account_id, contract, payload = bus.ctp_snapshots[0]
    assert account_id == 331
    assert contract == "rb2701"
    assert payload["source"] == "ctp"
    assert payload["account_id"] == 331
    assert payload["depth_levels"] == 1
    # F80-A3/A4：CTP 快照必须带同源昨结算，不能只有 last/盘口。
    assert payload["pre_settlement"] == "3400"
    assert payload["pre_close"] == "3390"
    assert payload["open"] == "3410"
    assert payload["high"] == "3460"
    assert payload["low"] == "3380"
    assert payload["avg"] == "3420"
    # tick 流同样带来源/账号，且账号不是 None
    assert bus.ticks[-1]["source"] == "ctp"
    assert bus.ticks[-1]["account_id"] == 331


async def test_ctp_market_data_session_listener_reports_up_and_down() -> None:
    """F80 §8.4：worker READY/DISCONNECTED 必须回调 up/down（读端置 session_down）。"""
    bus = FakeBus()
    md = A.CtpMarketData(A.CtpConfig(account_id=331), bus, {"rb": _instrument()})
    states: list[str] = []

    async def _session(state: str) -> None:
        states.append(state)

    md.set_listeners(session=_session)
    await md._notify_session("down")  # noqa: SLF001 - 被测回调分发
    await md._notify_session("up")  # noqa: SLF001

    assert states == ["down", "up"]


async def test_ctp_market_data_consume_maps_ready_and_disconnect_to_session() -> None:
    """READY/DISCONNECTED 消息进入父进程消费循环后必须触发 session 回调。

    不启动真 worker：直接注入 item 队列并放 stop sentinel，验证接入点而非回调本身。
    """
    from queue import Empty

    bus = FakeBus()
    md = A.CtpMarketData(A.CtpConfig(account_id=331), bus, {"rb": _instrument()})
    states: list[str] = []
    md.set_listeners(session=lambda state: states.append(state))

    class _Items:
        def __init__(self) -> None:
            self.items = [
                {"type": "ready"},
                {"type": "disconnected", "reason": 7},
            ]

        def get_nowait(self) -> dict[str, Any]:
            if self.items:
                return self.items.pop(0)
            raise Empty

    md._mp_queue = _Items()  # noqa: SLF001 - 隔离真实子进程
    await md._queue.put(None)
    await md._consume()  # noqa: SLF001

    assert states == ["up", "down"]


async def test_ctp_market_data_without_account_writes_no_snapshot(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bus = FakeBus()
    md = A.CtpMarketData(A.CtpConfig(), bus, {"rb": _instrument()})
    md.subscribe(["rb"])
    caplog.set_level(logging.ERROR)

    await md._on_tick(_depth_dict("rb2701", "3450"))
    await md._on_tick(_depth_dict("rb2701", "3451"))

    assert bus.tq_snapshots == []
    assert bus.ctp_snapshots == []
    assert len(bus.ticks) == 2
    assert "account_id" not in bus.ticks[-1]
    assert caplog.text.count("缺少合法 account_id") == 1


def test_ctp_market_data_ready_requires_live_worker() -> None:
    """协调器对齐订阅前必须等 worker 登录就绪（未就绪指令会被丢弃）。"""
    md = A.CtpMarketData(A.CtpConfig(account_id=331), FakeBus(), {"rb": _instrument()})

    assert md.ready is False
    md._ready.set()  # noqa: SLF001 - 模拟登录回调
    assert md.ready is False  # 没有 worker 进程
    md._worker = SimpleNamespace(is_alive=lambda: True)  # type: ignore[assignment]
    assert md.ready is True
    md._worker = SimpleNamespace(is_alive=lambda: False)  # type: ignore[assignment]
    assert md.ready is False


# ---------------------------------------------------------------- account 解析


async def test_from_active_account_without_active_account_is_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import futures_trading.trading.application.account_service as account_module

    monkeypatch.setattr(account_module, "AccountService", lambda: _FakeAccountService([]))

    assert await A.CtpConfig.from_active_account() is None


async def test_from_active_account_db_failure_is_fail_closed_without_leaking_credentials(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import futures_trading.trading.application.account_service as account_module

    monkeypatch.setattr(account_module, "AccountService", _BoomAccountService)
    caplog.set_level(logging.DEBUG)

    assert await A.CtpConfig.from_active_account() is None
    assert "pw-secret" not in caplog.text
    assert "RuntimeError" in caplog.text


async def test_from_active_account_carries_account_id_without_logging_credentials(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import futures_trading.trading.application.account_service as account_module

    monkeypatch.setattr(
        account_module, "AccountService", lambda: _FakeAccountService([_account_item()])
    )
    caplog.set_level(logging.DEBUG)

    config = await A.CtpConfig.from_active_account()

    assert config is not None
    assert config.account_id == 331
    assert config.user_id == "sim-user"
    assert "pw-secret" not in caplog.text
    assert "0000000000000000" not in caplog.text


@pytest.mark.parametrize("raw_account_id", [None, 0, -1, True, "abc"])
async def test_from_active_account_rejects_invalid_account_id(
    monkeypatch: pytest.MonkeyPatch, raw_account_id: Any
) -> None:
    import futures_trading.trading.application.account_service as account_module

    monkeypatch.setattr(
        account_module,
        "AccountService",
        lambda: _FakeAccountService([_account_item(account_id=raw_account_id)]),
    )

    assert await A.CtpConfig.from_active_account() is None


# ---------------------------------------------------------------- TQ payload


def _quote() -> SimpleNamespace:
    return SimpleNamespace(
        datetime="2026-11-12 09:30:00.000000",
        last_price=3032.0,
        highest=3039.0,
        lowest=3028.0,
        open=3025.0,
        average=3030.5,
        pre_settlement=3031.0,
        pre_close=3024.0,
        volume=123456,
        amount=1.0,
        open_interest=789012,
        underlying_symbol="SHFE.rb2701",
        bid_price1=3031.0,
        bid_volume1=12,
        ask_price1=3033.0,
        ask_volume1=8,
    )


def test_tq_quote_payload_marks_source_and_depth_levels() -> None:
    payload = _quote_payload(_quote(), "rb")

    assert payload["source"] == "tq"
    assert "account_id" not in payload
    assert payload["depth_levels"] == 1
    assert payload["bids"] == [["3031.0", "12"]]
    assert payload["asks"] == [["3033.0", "8"]]


class _FakeProcess:
    """worker 进程替身：手动控制存活/退出状态。"""

    def __init__(self, *, alive: bool = True, exitcode: int | None = None) -> None:
        self.pid = 4321
        self.exitcode = exitcode
        self.alive = alive
        self.terminated = False
        self.joined = False

    def is_alive(self) -> bool:
        return self.alive

    def terminate(self) -> None:
        self.terminated = True
        self.alive = False

    def join(self, timeout: float | None = None) -> None:
        del timeout
        self.joined = True


async def test_worker_exit_marks_session_down_before_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """supervise 检测 worker 退出：先 session down（旧快照立即失效）再重建。"""
    md = A.CtpMarketData(A.CtpConfig(account_id=331), FakeBus(), {"rb": _instrument()})
    states: list[str] = []
    md.set_listeners(session=lambda state: states.append(state))
    md._worker = _FakeProcess(alive=False, exitcode=1)  # noqa: SLF001
    md._ready.set()  # noqa: SLF001
    restarted: list[bool] = []
    monkeypatch.setattr(md, "_start_worker", lambda: restarted.append(True))

    changed = await md._restart_if_dead()  # noqa: SLF001

    assert changed is True
    assert states == ["down"]
    assert restarted == [True]
    assert md.ready is False  # 新 worker READY 前不可用


async def test_pause_notifies_session_down() -> None:
    """窗口外 pause 主动停 worker 前必须先置 session_down。"""
    md = A.CtpMarketData(A.CtpConfig(account_id=331), FakeBus(), {"rb": _instrument()})
    states: list[str] = []
    md.set_listeners(session=lambda state: states.append(state))
    worker = _FakeProcess()
    md._worker = worker  # noqa: SLF001
    md._ready.set()  # noqa: SLF001

    paused = await md.pause()

    assert paused is True
    assert states == ["down"]
    assert worker.terminated is True
    assert worker.joined is True
    assert md.ready is False


async def test_resume_after_ready_notifies_session_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """READY 重建会话后只发 up（pending/unknown）；首 tick 前不得恢复旧价。"""
    md = A.CtpMarketData(A.CtpConfig(account_id=331), FakeBus(), {"rb": _instrument()})
    states: list[str] = []
    md.set_listeners(session=lambda state: states.append(state))
    md._worker = None  # noqa: SLF001
    md._supervisor = None  # noqa: SLF001
    worker = _FakeProcess()

    async def _noop() -> None:
        return None

    monkeypatch.setattr(md, "_start_worker", lambda: setattr(md, "_worker", worker))
    monkeypatch.setattr(md, "_drain_until_ready", lambda _timeout: True)
    monkeypatch.setattr(md, "_consume", _noop)
    monkeypatch.setattr(md, "_supervise", _noop)

    started = await md.resume()

    assert started is True
    assert states == ["up"]
    # 清理 no-op 协程任务
    for task in (md._consumer, md._supervisor):  # noqa: SLF001
        if task is not None:
            await task


async def test_resume_without_ready_does_not_notify_session_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未就绪（认证超时）不得发送 up，避免把旧快照提前当新会话。"""
    md = A.CtpMarketData(A.CtpConfig(account_id=331), FakeBus(), {"rb": _instrument()})
    states: list[str] = []
    md.set_listeners(session=lambda state: states.append(state))
    md._worker = None  # noqa: SLF001
    md._supervisor = None  # noqa: SLF001

    async def _noop() -> None:
        return None

    monkeypatch.setattr(
        md, "_start_worker", lambda: setattr(md, "_worker", _FakeProcess())
    )
    monkeypatch.setattr(md, "_drain_until_ready", lambda _timeout: False)
    monkeypatch.setattr(md, "_consume", _noop)
    monkeypatch.setattr(md, "_supervise", _noop)

    await md.resume()

    assert states == []
    for task in (md._consumer, md._supervisor):  # noqa: SLF001
        if task is not None:
            await task


async def test_stale_tick_after_disconnect_does_not_publish_or_verify() -> None:
    """down 后父进程队列残留 TICK：不写快照/不触发能力 verified（会话代次门）。"""
    from queue import Empty

    bus = FakeBus()
    md = A.CtpMarketData(A.CtpConfig(account_id=331), bus, {"rb": _instrument()})
    states: list[str] = []
    ticks: list[str] = []

    def _tick(contract: str, epoch: int) -> None:
        ticks.append(f"{contract}:{epoch}")

    md.set_listeners(tick=_tick, session=lambda state: states.append(state))
    md._ready.set()  # noqa: SLF001 - 模拟断线前已就绪
    before = md.session_epoch

    class _Items:
        def __init__(self) -> None:
            self.items = [
                {"type": "disconnected", "reason": 7},
                {"type": "tick", "data": _depth_dict("rb2701", "3450")},
            ]

        def get_nowait(self) -> dict[str, Any]:
            if self.items:
                return self.items.pop(0)
            raise Empty

    md._mp_queue = _Items()  # noqa: SLF001
    await md._queue.put(None)
    await md._consume()  # noqa: SLF001

    assert states == ["down"]
    assert md.session_epoch == before + 1
    assert ticks == []  # 残留 TICK 没有触发 on_tick -> 不会写回 verified
    assert bus.ticks == []
    assert bus.ctp_snapshots == []
    assert md._dropped_stale_ticks == 1  # noqa: SLF001


async def test_stop_notifies_session_down_before_exit() -> None:
    """stop() 主动退出也必须先置 session_down，防止旧快照在时效内被复用。"""
    md = A.CtpMarketData(A.CtpConfig(account_id=331), FakeBus(), {"rb": _instrument()})
    states: list[str] = []
    md.set_listeners(session=lambda state: states.append(state))
    md._ready.set()  # noqa: SLF001

    await md.stop()

    assert states == ["down"]
    assert md.ready is False
    assert md.session_epoch == 1
