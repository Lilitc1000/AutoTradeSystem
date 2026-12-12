"""扫描投递 client：心跳/队列/超时/协议/清理/worker 失败映射（INV-SCAN-03/08）。"""

from __future__ import annotations

import pytest

from futures_trading.common.settings import settings
from futures_trading.platform.backtest_scan_protocol import (
    ScanJobResponse,
    encode_response,
    jobs_key,
    request_key,
    response_key,
    worker_heartbeat_key,
)
from futures_trading.trading.infrastructure.backtest.scan_client import (
    RedisScanClient,
    ScanBusy,
    ScanExecutionFailed,
    ScanProtocol,
    ScanTimeout,
    ScanTooLarge,
    ScanUnavailable,
)

pytestmark = pytest.mark.asyncio

_RAW = {"symbols": ["rb"], "signal_intervals": ["day"], "execution_interval": "day"}
_COST = {"profiles": []}
_PREFIX = "autotrade"


class _ScanClientFakeRedis:
    """最小 async Redis 替身：心跳/队列长度/请求响应 key。"""

    def __init__(
        self,
        *,
        heartbeat: bool = True,
        queue_len: int = 0,
        response: str | None = None,
    ) -> None:
        self.heartbeat = heartbeat
        self.queue_len = queue_len
        self.response = response
        self.values: dict[str, str] = {}
        self.deleted: list[str] = []
        self.pushed: list[tuple[str, str]] = []
        self.closed = False

    async def ping(self) -> bool:
        return True

    async def exists(self, key: str) -> int:  # noqa: ARG002 - FakeRedis.exists 对齐真实签名，key 参数未被使用
        return 1 if self.heartbeat else 0

    async def llen(self, key: str) -> int:  # noqa: ARG002 - FakeRedis.llen 对齐真实签名，key 参数未被使用
        return self.queue_len

    async def set(self, key: str, value: str, *, ex: int | None = None) -> bool:
        del ex
        self.values[key] = value
        return True

    async def get(self, key: str) -> str | None:
        if ":backtest:scan:resp:" in key:
            return self.response
        return self.values.get(key)

    async def delete(self, key: str) -> int:
        self.deleted.append(key)
        self.values.pop(key, None)
        return 1

    async def lpush(self, key: str, value: str) -> int:
        self.pushed.append((key, value))
        return 1

    async def aclose(self) -> None:
        self.closed = True


def _client(redis: _ScanClientFakeRedis) -> RedisScanClient:
    return RedisScanClient(redis_client=redis)


async def test_scan_worker_heartbeat_missing_is_503() -> None:
    redis = _ScanClientFakeRedis(heartbeat=False)
    with pytest.raises(ScanUnavailable) as exc:
        await _client(redis).submit(_RAW, _COST)
    assert exc.value.code == "SCAN_UNAVAILABLE"
    assert redis.pushed == []


async def test_scan_queue_full_is_429(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "backtest_scan_busy_wait_seconds", 0.0)
    redis = _ScanClientFakeRedis(queue_len=settings.backtest_scan_max_queue)
    with pytest.raises(ScanBusy) as exc:
        await _client(redis).submit(_RAW, _COST)
    assert exc.value.code == "SCAN_BUSY"


async def test_scan_wait_timeout_is_504_when_worker_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "backtest_scan_wait_timeout_seconds", 0.02)
    monkeypatch.setattr(settings, "backtest_scan_poll_interval_seconds", 0.005)
    redis = _ScanClientFakeRedis(response=None)
    with pytest.raises(ScanTimeout) as exc:
        await _client(redis).submit(_RAW, _COST)
    assert exc.value.code == "SCAN_TIMEOUT"
    assert any(":backtest:scan:req:" in key for key in redis.deleted)


async def test_scan_wait_timeout_then_worker_stopped_is_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "backtest_scan_wait_timeout_seconds", 0.02)
    monkeypatch.setattr(settings, "backtest_scan_poll_interval_seconds", 0.005)
    redis = _ScanClientFakeRedis(response=None)
    # 首次心跳存在（投递前），等待超时时心跳消失（worker 停止）。
    calls = {"n": 0}

    async def exists(key: str) -> int:  # noqa: ARG001 - 替换 exists 的假实现需对齐真实签名，key 参数未被使用
        calls["n"] += 1
        return 1 if calls["n"] == 1 else 0

    redis.exists = exists  # type: ignore[method-assign]  # 测试 monkeypatch 替换 redis.exists 方法，mypy 不接受方法重绑定
    with pytest.raises(ScanUnavailable):
        await _client(redis).submit(_RAW, _COST)


async def test_scan_protocol_invalid_is_503() -> None:
    redis = _ScanClientFakeRedis(response="{not-json")
    with pytest.raises(ScanProtocol) as exc:
        await _client(redis).submit(_RAW, _COST)
    assert exc.value.code == "SCAN_PROTOCOL_INVALID"


async def test_scan_normal_response_returns_result_and_cleans_keys() -> None:
    result = {"candidate_count": 2, "results": [], "failures": []}
    request_id: dict[str, str] = {}

    redis = _ScanClientFakeRedis()
    original_set = redis.set

    async def set_and_capture(key: str, value: str, *, ex: int | None = None) -> bool:
        if ":backtest:scan:req:" in key:
            request_id["id"] = key.rsplit(":", 1)[-1]
        return await original_set(key, value, ex=ex)

    redis.set = set_and_capture  # type: ignore[method-assign]  # 测试 monkeypatch 替换 redis.set 方法，mypy 不接受方法重绑定
    redis.response = encode_response(ScanJobResponse(request_id="placeholder", ok=True, result=result))
    # request_id 未知时用占位会触发 request_id 不一致；先拿到 id 再设置响应。
    original_get = redis.get

    async def get(key: str) -> str | None:
        if ":backtest:scan:resp:" in key:
            redis.response = encode_response(ScanJobResponse(request_id=request_id["id"], ok=True, result=result))
        return await original_get(key)

    redis.get = get  # type: ignore[method-assign]  # 测试 monkeypatch 替换 redis.get 方法，mypy 不接受方法重绑定

    assert await _client(redis).submit(_RAW, _COST) == result
    assert redis.pushed[0][0] == jobs_key(_PREFIX)
    assert request_key(_PREFIX, request_id["id"]) in redis.deleted
    assert response_key(_PREFIX, request_id["id"]) in redis.deleted
    assert worker_heartbeat_key(_PREFIX) == f"{_PREFIX}:proc:backtest_worker:hb"


async def test_scan_worker_error_maps_status_code_and_context() -> None:
    request_id: dict[str, str] = {}
    redis = _ScanClientFakeRedis()
    original_set = redis.set

    async def set_and_capture(key: str, value: str, *, ex: int | None = None) -> bool:
        if ":backtest:scan:req:" in key:
            request_id["id"] = key.rsplit(":", 1)[-1]
        return await original_set(key, value, ex=ex)

    redis.set = set_and_capture  # type: ignore[method-assign]  # 测试 monkeypatch 替换 redis.set 方法，mypy 不接受方法重绑定

    async def get(key: str) -> str | None:
        if ":backtest:scan:resp:" in key:
            return encode_response(
                ScanJobResponse(
                    request_id=request_id["id"],
                    ok=False,
                    error={
                        "status_code": 422,
                        "code": "SCAN_ALL_CANDIDATES_FAILED",
                        "message": "全部候选失败",
                        "context": {"failures": [{"candidate_index": 0}]},
                    },
                )
            )
        return redis.values.get(key)

    redis.get = get  # type: ignore[method-assign]  # 测试 monkeypatch 替换 redis.get 方法，mypy 不接受方法重绑定
    with pytest.raises(ScanExecutionFailed) as exc:
        await _client(redis).submit(_RAW, _COST)
    assert exc.value.status_code == 422
    assert exc.value.code == "SCAN_ALL_CANDIDATES_FAILED"
    assert exc.value.context["failures"] == [{"candidate_index": 0}]


async def test_scan_oversize_request_is_413(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "backtest_scan_max_request_bytes", 16)
    redis = _ScanClientFakeRedis()
    with pytest.raises(ScanTooLarge) as exc:
        await _client(redis).submit({"symbols": ["rb"] * 100}, _COST)
    assert exc.value.code == "SCAN_TOO_LARGE"
    assert redis.pushed == []
