"""Wave S3-A：trade_gateway 结算单只读拉取通道（fake 会话/总线/Redis）。

守住的边界：

- 有会话 → 复用现有 worker 查询；无会话 → NO_SESSION，绝不建会话/降级直连；
- 成功写 ``settlement.fetch.result:<job_id>``（TTL 120s，含 raw_b64/
  trading_day/packets）并 publish 完成；失败只回错误码；
- 网关不落库、不碰快照/对账错误处理；
- 慢查询串行排队（上限 1），独立 task 异常隔离，不阻塞事件循环/订单路径。
"""

from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from typing import Any

import pytest

from futures_trading.processes import trade_gateway as tg_module
from futures_trading.processes.trade_gateway import TradeGateway

pytestmark = pytest.mark.asyncio

RAW = b"\xc8\xd5\xc6\xda Date\xa3\xba20261103\n"  # GBK：“日期 Date：20261103”
RAW_B64 = base64.b64encode(RAW).decode("ascii")


class FakeRedis:
    """只实现结果写入的 async Redis 替身。"""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.ttl: dict[str, int | None] = {}
        self.closed = False

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.data[key] = value
        self.ttl[key] = ex

    async def aclose(self) -> None:
        self.closed = True


class FakeBus:
    def __init__(self, messages: list[dict[str, Any]] | None = None) -> None:
        self._messages = list(messages or [])
        self.published: list[tuple[str, dict[str, Any]]] = []

    async def subscribe(self, *channels: str):  # noqa: ARG002
        for payload in self._messages:
            yield tg_module.SETTLEMENT_FETCH_REQUEST_CHANNEL, payload

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        self.published.append((channel, payload))


class FakeGateway:
    """CtpTradeGateway.query_settlement 替身；记录并发与调用顺序。"""

    def __init__(
        self,
        *,
        result: dict[str, Any] | None = None,
        delay: float = 0.0,
        error: Exception | None = None,
        ready: bool = True,
    ) -> None:
        self.result = result or {
            "status": "ok",
            "trading_day": "20261103",
            "requested_trading_day": "20261103",
            "packets": 3,
            "raw_b64": RAW_B64,
        }
        self.delay = delay
        self.error = error
        self.ready = ready
        self.calls: list[str | None] = []
        self.active = 0
        self.max_active = 0

    async def query_settlement(self, trading_day: str | None = None) -> dict[str, Any]:
        self.calls.append(trading_day)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            if self.error is not None:
                raise self.error
            return dict(self.result)
        finally:
            self.active -= 1


def _session(gateway: Any, account_id: int = 1) -> SimpleNamespace:
    return SimpleNamespace(account_id=account_id, gateway=gateway, active=True, retained=False)


def _payload(
    job_id: str, *, account_id: Any = 1, trading_day: str = "20261103"
) -> dict[str, Any]:
    return {
        "job_id": job_id,
        "account_id": account_id,
        "trading_day": trading_day,
        "request_id": "req-" + job_id,
    }


async def _handle(
    gateway: TradeGateway,
    sessions: dict[int, Any],
    payload: dict[str, Any],
    *,
    bus: FakeBus,
    redis: FakeRedis,
) -> None:
    await gateway._handle_settlement_fetch_request(  # noqa: SLF001
        sessions, payload, bus=bus, client=redis
    )


async def test_success_writes_result_key_and_publishes_done() -> None:
    gateway = TradeGateway([], dry_run=True)
    fake_gateway = FakeGateway()
    sessions = {1: _session(fake_gateway)}
    bus = FakeBus()
    redis = FakeRedis()

    await _handle(gateway, sessions, _payload("job-1"), bus=bus, redis=redis)

    key = f"{tg_module.SETTLEMENT_FETCH_RESULT_KEY}:job-1"
    result = json.loads(redis.data[key])
    assert result["ok"] is True
    assert result["raw_b64"] == RAW_B64
    assert result["trading_day"] == "20261103"
    assert result["packets"] == 3
    assert result["request_id"] == "req-job-1"
    assert redis.ttl[key] == tg_module.SETTLEMENT_FETCH_RESULT_TTL_SECONDS
    assert fake_gateway.calls == ["20261103"]

    channel, done = bus.published[-1]
    assert channel == tg_module.SETTLEMENT_FETCH_DONE_CHANNEL
    assert done == {
        "job_id": "job-1",
        "account_id": 1,
        "trading_day": "20261103",
        "request_id": "req-job-1",
        "ok": True,
        "error_code": None,
        "result_key": key,
    }
    # 不把原文写进完成通知
    assert RAW_B64 not in json.dumps(done)


async def test_no_session_returns_no_session_without_querying() -> None:
    gateway = TradeGateway([], dry_run=True)
    fake_gateway = FakeGateway()
    bus = FakeBus()
    redis = FakeRedis()

    await _handle(gateway, {2: _session(fake_gateway, 2)}, _payload("job-2"), bus=bus, redis=redis)

    result = json.loads(redis.data[f"{tg_module.SETTLEMENT_FETCH_RESULT_KEY}:job-2"])
    assert result["ok"] is False
    assert result["error_code"] == "NO_SESSION"
    assert "raw_b64" not in result
    assert fake_gateway.calls == []  # 不建会话、不直连
    assert bus.published[-1][1]["error_code"] == "NO_SESSION"


async def test_query_failure_returns_error_code_only() -> None:
    gateway = TradeGateway([], dry_run=True)
    fake_gateway = FakeGateway(error=RuntimeError("柜台查询失败 ErrorID=3"))
    sessions = {1: _session(fake_gateway)}
    bus = FakeBus()
    redis = FakeRedis()

    await _handle(gateway, sessions, _payload("job-3"), bus=bus, redis=redis)

    result = json.loads(redis.data[f"{tg_module.SETTLEMENT_FETCH_RESULT_KEY}:job-3"])
    assert result["ok"] is False
    assert result["error_code"] == "QUERY_FAILED"
    assert "raw_b64" not in result


async def test_timeout_returns_timeout_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tg_module, "SETTLEMENT_FETCH_TIMEOUT_SECONDS", 0.05)
    gateway = TradeGateway([], dry_run=True)
    fake_gateway = FakeGateway(delay=0.2)
    sessions = {1: _session(fake_gateway)}
    bus = FakeBus()
    redis = FakeRedis()

    await _handle(gateway, sessions, _payload("job-4"), bus=bus, redis=redis)

    result = json.loads(redis.data[f"{tg_module.SETTLEMENT_FETCH_RESULT_KEY}:job-4"])
    assert result["error_code"] == "TIMEOUT"


@pytest.mark.parametrize(
    ("status", "code"),
    [
        ("empty", "EMPTY"),
        ("too_large", "TOO_LARGE"),
        ("decode_failed", "DECODE_FAILED"),
    ],
)
async def test_worker_classification_maps_to_error_codes(status: str, code: str) -> None:
    gateway = TradeGateway([], dry_run=True)
    fake_gateway = FakeGateway(result={"status": status, "packets": 1})
    sessions = {1: _session(fake_gateway)}
    bus = FakeBus()
    redis = FakeRedis()

    await _handle(gateway, sessions, _payload("job-x"), bus=bus, redis=redis)

    result = json.loads(redis.data[f"{tg_module.SETTLEMENT_FETCH_RESULT_KEY}:job-x"])
    assert result["error_code"] == code
    assert "raw_b64" not in result


async def test_gateway_does_not_touch_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """网关只回传原文/分类；不落库、不共享快照/对账错误处理。"""

    def _forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("结算单拉取通道不得访问数据库")

    monkeypatch.setattr(tg_module.database, "session", _forbidden)
    gateway = TradeGateway([], dry_run=True)
    fake_gateway = FakeGateway()
    sessions = {1: _session(fake_gateway)}
    bus = FakeBus()
    redis = FakeRedis()

    await _handle(gateway, sessions, _payload("job-5"), bus=bus, redis=redis)

    result = json.loads(redis.data[f"{tg_module.SETTLEMENT_FETCH_RESULT_KEY}:job-5"])
    assert result["ok"] is True
    assert gateway._settlement_fetch_inflight == 0  # noqa: SLF001


async def test_requests_are_serialized_and_do_not_block_event_loop() -> None:
    """慢查询串行排队（并发上限 1），事件循环仍可调度其它协程。"""
    gateway = TradeGateway([], dry_run=True)
    fake_gateway = FakeGateway(delay=0.1)
    sessions = {1: _session(fake_gateway)}
    bus = FakeBus([_payload("job-a"), _payload("job-b", trading_day="20261104")])
    redis = FakeRedis()
    gateway._settlement_fetch_redis = redis  # noqa: SLF001
    gateway._bus = bus  # noqa: SLF001

    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.01)

    ticker_task = asyncio.create_task(ticker())
    loop_task = asyncio.create_task(gateway._settlement_fetch_loop(sessions))  # noqa: SLF001
    await asyncio.wait_for(loop_task, timeout=3)
    ticker_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await ticker_task

    assert fake_gateway.calls == ["20261103", "20261104"]
    assert fake_gateway.max_active == 1
    assert ticks >= 3  # 慢查询期间事件循环未被阻塞


async def test_loop_isolates_single_request_exception() -> None:
    """单请求异常不终止通道：后续请求照常处理并各自发布完成通知。"""
    gateway = TradeGateway([], dry_run=True)
    first = FakeGateway(error=RuntimeError("boom"))
    second = FakeGateway()
    sessions = {1: _session(first), 2: _session(second, 2)}
    bus = FakeBus([_payload("job-bad", account_id=1), _payload("job-good", account_id=2)])
    redis = FakeRedis()
    gateway._settlement_fetch_redis = redis  # noqa: SLF001
    gateway._bus = bus  # noqa: SLF001

    await asyncio.wait_for(
        gateway._settlement_fetch_loop(sessions),  # noqa: SLF001
        timeout=3,
    )

    assert json.loads(redis.data[f"{tg_module.SETTLEMENT_FETCH_RESULT_KEY}:job-bad"])[
        "error_code"
    ] == "QUERY_FAILED"
    assert json.loads(redis.data[f"{tg_module.SETTLEMENT_FETCH_RESULT_KEY}:job-good"])[
        "ok"
    ] is True
    assert len(bus.published) == 2


async def test_session_not_ready_returns_session_not_ready_without_querying() -> None:
    """会话存在但 worker 未就绪 → SESSION_NOT_READY（绝不能回 NO_SESSION）。

    NO_SESSION 是 fetcher 降级直连的唯一授权；drain/重连中的会话若伪装成
    “无会话”，fetcher 会在 20s 后二次登录互踢。网关不重建、不直连。
    """
    gateway = TradeGateway([], dry_run=True)
    fake_gateway = FakeGateway(ready=False)
    bus = FakeBus()
    redis = FakeRedis()

    await _handle(
        gateway,
        {1: _session(fake_gateway)},
        _payload("job-not-ready"),
        bus=bus,
        redis=redis,
    )

    result = json.loads(
        redis.data[f"{tg_module.SETTLEMENT_FETCH_RESULT_KEY}:job-not-ready"]
    )
    assert result["ok"] is False
    assert result["error_code"] == "SESSION_NOT_READY"
    assert "raw_b64" not in result
    assert fake_gateway.calls == []
    assert bus.published[-1][1]["error_code"] == "SESSION_NOT_READY"


async def test_missing_account_id_is_invalid_request() -> None:
    gateway = TradeGateway([], dry_run=True)
    bus = FakeBus()
    redis = FakeRedis()

    await _handle(
        gateway,
        {},
        {"job_id": "job-no-account", "trading_day": "20261103", "request_id": "r"},
        bus=bus,
        redis=redis,
    )

    result = json.loads(
        redis.data[f"{tg_module.SETTLEMENT_FETCH_RESULT_KEY}:job-no-account"]
    )
    assert result["ok"] is False
    assert result["error_code"] == "INVALID_REQUEST"
    assert "raw_b64" not in result


async def test_missing_job_id_still_publishes_invalid_request() -> None:
    """缺 job_id 无结果 key，但必须发布 INVALID_REQUEST，不能只让 fetcher 超时。"""
    gateway = TradeGateway([], dry_run=True)
    bus = FakeBus()
    redis = FakeRedis()

    await _handle(
        gateway,
        {},
        {"account_id": 1, "trading_day": "20261103", "request_id": "r"},
        bus=bus,
        redis=redis,
    )

    assert redis.data == {}
    channel, done = bus.published[-1]
    assert channel == tg_module.SETTLEMENT_FETCH_DONE_CHANNEL
    assert done["error_code"] == "INVALID_REQUEST"
    assert done["result_key"] == ""


async def test_invalid_trading_day_format_is_invalid_request() -> None:
    gateway = TradeGateway([], dry_run=True)
    fake_gateway = FakeGateway()
    bus = FakeBus()
    redis = FakeRedis()

    await _handle(
        gateway,
        {1: _session(fake_gateway)},
        _payload("job-iso", trading_day="2026-11-03"),
        bus=bus,
        redis=redis,
    )

    result = json.loads(redis.data[f"{tg_module.SETTLEMENT_FETCH_RESULT_KEY}:job-iso"])
    assert result["error_code"] == "INVALID_REQUEST"
    assert fake_gateway.calls == []


async def test_ok_with_empty_raw_is_query_failed() -> None:
    """``ok`` 仅表示拿到可导入原文；原文为空必须 QUERY_FAILED。"""
    gateway = TradeGateway([], dry_run=True)
    fake_gateway = FakeGateway(
        result={"status": "ok", "trading_day": "20261103", "packets": 1, "raw_b64": ""}
    )
    bus = FakeBus()
    redis = FakeRedis()

    await _handle(
        gateway,
        {1: _session(fake_gateway)},
        _payload("job-empty-raw"),
        bus=bus,
        redis=redis,
    )

    result = json.loads(
        redis.data[f"{tg_module.SETTLEMENT_FETCH_RESULT_KEY}:job-empty-raw"]
    )
    assert result["ok"] is False
    assert result["error_code"] == "QUERY_FAILED"
    assert "raw_b64" not in result
