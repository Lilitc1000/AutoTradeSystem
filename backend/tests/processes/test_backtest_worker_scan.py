"""backtest_worker 扫描消费：回测优先/共享槽/超时/关闭/错误响应/无 DB（S8b）。

只测 worker 的扫描路径；真实 bwrap 由 E2E/沙箱专项覆盖，这里注入 fake runner。
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from typing import Any

import pytest

from futures_trading.common.settings import settings
from futures_trading.platform.backtest_scan_protocol import (
    ScanJobRequest,
    decode_response,
    encode_request,
    request_key,
    response_key,
)
from futures_trading.platform.sandbox import SandboxUnavailable
from futures_trading.processes import backtest_worker
from futures_trading.trading.application.strategy.backtest import scan as scan_module
from futures_trading.trading.application.strategy.backtest.scan import (
    ScanExecutionCancelled,
    ScanExecutionTimeout,
    ScanRequestError,
)

pytestmark = pytest.mark.asyncio

_RAW = {
    "symbols": ["rb"],
    "signal_intervals": ["day"],
    "execution_interval": "day",
    "strategy_kind": "CODE",
}
_IR_RAW = {
    "symbols": ["rb"],
    "signal_intervals": ["day"],
    "execution_interval": "day",
    "strategy_kind": "IR",
}
_COST = {"profiles": []}
_RID = "scan-req-1"
_PREFIX = settings.redis_key_prefix


class _ScanWorkerFakeRedis:
    """最小 async Redis 替身：请求/响应 key + 扫描队列 + 回测队列长度。"""

    def __init__(
        self,
        values: dict[str, str] | None = None,
        *,
        backtest_queue_len: int = 0,
        scan_items: list[str] | None = None,
    ) -> None:
        self.values = dict(values or {})
        self.backtest_queue_len = backtest_queue_len
        self.scan_items = list(scan_items or [])
        self.brpop_calls = 0
        self.pushed: list[tuple[str, str]] = []

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def set(self, key: str, value: str, *, ex: int | None = None) -> bool:
        del ex
        self.values[key] = value
        return True

    async def delete(self, key: str) -> int:
        self.values.pop(key, None)
        return 1

    async def llen(self, key: str) -> int:  # noqa: ARG002 - FakeRedis.llen 对齐真实签名，key 参数未被使用
        return self.backtest_queue_len

    async def brpop(self, key: str, timeout: int = 0) -> list[str] | None:
        del timeout
        self.brpop_calls += 1
        if self.scan_items:
            return [key, self.scan_items.pop(0)]
        await asyncio.sleep(0)
        return None

    async def lpush(self, key: str, value: str) -> int:
        self.pushed.append((key, value))
        return 1


def _request_payload(raw: dict[str, Any] | None = None) -> str:
    return encode_request(ScanJobRequest(request_id=_RID, raw=raw or _RAW, cost_snapshot=_COST))


def _fake_scan_runner(
    raw: dict[str, Any],
    snapshot: dict[str, Any],
    *,
    exec_timeout_seconds: float | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    del raw, snapshot, exec_timeout_seconds, cancel_event
    return {"candidate_count": 1, "results": [], "failures": []}


def _scan_worker(
    runner: backtest_worker.ScanRunner,
    *,
    ir_runner: backtest_worker.ScanRunner | None = None,
) -> backtest_worker.BacktestWorker:
    return backtest_worker.BacktestWorker(scan_runner=runner, ir_scan_runner=ir_runner)


def _response(redis: _ScanWorkerFakeRedis) -> dict[str, Any]:
    raw = redis.values[response_key(_PREFIX, _RID)]
    return decode_response(raw, request_id=_RID).to_payload()


async def test_scan_consumes_job_and_writes_result() -> None:
    result = {"candidate_count": 1, "results": [{"candidate_index": 0}], "failures": []}

    def _ok_runner(*args: Any, **kwargs: Any) -> dict[str, Any]:
        del args, kwargs
        return result

    redis = _ScanWorkerFakeRedis({request_key(_PREFIX, _RID): _request_payload()})
    await _scan_worker(_ok_runner)._scan_consumer.process_request(_RID, redis=redis)

    payload = _response(redis)
    assert payload["ok"] is True
    assert payload["result"] == result
    assert request_key(_PREFIX, _RID) not in redis.values


async def test_scan_dispatches_ir_to_ir_runner() -> None:
    """IR 请求只走 run_ir_scan，不得落入 CODE bwrap 执行器。"""
    calls: list[str] = []

    def _code(*args: Any, **kwargs: Any) -> dict[str, Any]:
        del args, kwargs
        calls.append("code")
        raise AssertionError("IR 扫描不得调用 CODE 沙箱执行器")

    def _ir(*args: Any, **kwargs: Any) -> dict[str, Any]:
        del args, kwargs
        calls.append("ir")
        return {"strategy_id": "stg-ir", "results": [], "failures": []}

    redis = _ScanWorkerFakeRedis({request_key(_PREFIX, _RID): _request_payload(_IR_RAW)})
    await _scan_worker(_code, ir_runner=_ir)._scan_consumer.process_request(_RID, redis=redis)

    assert calls == ["ir"]
    payload = _response(redis)
    assert payload["ok"] is True
    assert payload["result"]["strategy_id"] == "stg-ir"


async def test_scan_missing_strategy_kind_is_503() -> None:
    """缺少/未知 strategy_kind：不猜测类型，写 503 让 API fail-closed。"""
    raw = dict(_RAW)
    raw.pop("strategy_kind")
    redis = _ScanWorkerFakeRedis({request_key(_PREFIX, _RID): _request_payload(raw)})
    await _scan_worker(_fake_scan_runner)._scan_consumer.process_request(_RID, redis=redis)

    error = _response(redis)["error"]
    assert error["status_code"] == 503
    assert error["code"] == "SCAN_PROTOCOL_INVALID"
    assert request_key(_PREFIX, _RID) not in redis.values


async def test_scan_unknown_strategy_kind_is_503() -> None:
    raw = {**_RAW, "strategy_kind": "LEGACY"}
    redis = _ScanWorkerFakeRedis({request_key(_PREFIX, _RID): _request_payload(raw)})
    await _scan_worker(_fake_scan_runner)._scan_consumer.process_request(_RID, redis=redis)

    error = _response(redis)["error"]
    assert error["status_code"] == 503
    assert error["code"] == "SCAN_PROTOCOL_INVALID"


async def test_scan_missing_request_is_skipped() -> None:
    redis = _ScanWorkerFakeRedis()
    await _scan_worker(_fake_scan_runner)._scan_consumer.process_request(_RID, redis=redis)
    assert response_key(_PREFIX, _RID) not in redis.values


async def test_scan_protocol_error_writes_503() -> None:
    redis = _ScanWorkerFakeRedis({request_key(_PREFIX, _RID): "{not-json"})
    await _scan_worker(_fake_scan_runner)._scan_consumer.process_request(_RID, redis=redis)
    error = _response(redis)["error"]
    assert error["status_code"] == 503
    assert error["code"] == "SCAN_PROTOCOL_INVALID"
    assert request_key(_PREFIX, _RID) not in redis.values


async def test_scan_exec_timeout_maps_to_504() -> None:
    def _timeout(*args: Any, **kwargs: Any) -> dict[str, Any]:
        del args, kwargs
        raise ScanExecutionTimeout("执行超时")

    redis = _ScanWorkerFakeRedis({request_key(_PREFIX, _RID): _request_payload()})
    await _scan_worker(_timeout)._scan_consumer.process_request(_RID, redis=redis)
    error = _response(redis)["error"]
    assert error["status_code"] == 504
    assert error["code"] == "SCAN_EXEC_TIMEOUT"


async def test_scan_sandbox_unavailable_maps_to_503() -> None:
    def _unavailable(*args: Any, **kwargs: Any) -> dict[str, Any]:
        del args, kwargs
        raise SandboxUnavailable("no bwrap")

    redis = _ScanWorkerFakeRedis({request_key(_PREFIX, _RID): _request_payload()})
    await _scan_worker(_unavailable)._scan_consumer.process_request(_RID, redis=redis)
    error = _response(redis)["error"]
    assert error["status_code"] == 503
    assert error["code"] == "SCAN_UNAVAILABLE"


async def test_scan_all_candidates_failed_keeps_failures() -> None:
    def _all_failed(*args: Any, **kwargs: Any) -> dict[str, Any]:
        del args, kwargs
        raise ScanRequestError(
            "SCAN_ALL_CANDIDATES_FAILED",
            "全部候选失败",
            candidate_count=1,
            failures=[{"candidate_index": 0, "code": "CANDIDATE_FAILED"}],
        )

    redis = _ScanWorkerFakeRedis({request_key(_PREFIX, _RID): _request_payload()})
    await _scan_worker(_all_failed)._scan_consumer.process_request(_RID, redis=redis)
    error = _response(redis)["error"]
    assert error["status_code"] == 422
    assert error["code"] == "SCAN_ALL_CANDIDATES_FAILED"
    assert error["context"]["failures"] == [{"candidate_index": 0, "code": "CANDIDATE_FAILED"}]


async def test_scan_real_runner_maps_structured_sandbox_error_to_422(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """不 mock runner：真实 run_sandboxed_scan + stub 子进程输出结构化 error。

    验证「全部候选失败」经沙箱子进程 → 父进程重建 → consumer 写 422+context
    的完整链路，而不是被压成 503 SCAN_UNAVAILABLE。
    """
    failures = [
        {"candidate_index": 0, "code": "CANDIDATE_FAILED", "message": "boom"},
        {"candidate_index": 1, "code": "CANDIDATE_FAILED", "message": "boom"},
    ]
    payload = {
        "type": "error",
        "error": {
            "status_code": 422,
            "code": "SCAN_ALL_CANDIDATES_FAILED",
            "message": "2 个候选全部失败",
            "context": {"candidate_count": 2, "failures": failures},
        },
    }
    line = json.dumps(payload, ensure_ascii=True)
    script = f"import sys\nsys.stdin.readline()\nsys.stdout.write({line!r} + '\\n')\nsys.stdout.flush()\n"
    monkeypatch.setattr(scan_module, "ensure_cache_readable", lambda: None)
    monkeypatch.setattr(scan_module, "sandbox_preexec", lambda _limits: None)
    monkeypatch.setattr(
        scan_module,
        "build_sandbox_command",
        lambda **_kwargs: [sys.executable, "-c", script],
    )

    redis = _ScanWorkerFakeRedis({request_key(_PREFIX, _RID): _request_payload()})
    # 不注入 runner → 使用真实 run_sandboxed_scan。
    await backtest_worker.BacktestWorker()._scan_consumer.process_request(_RID, redis=redis)

    error = _response(redis)["error"]
    assert error["status_code"] == 422
    assert error["code"] == "SCAN_ALL_CANDIDATES_FAILED"
    assert error["context"]["candidate_count"] == 2
    assert error["context"]["failures"] == failures


async def test_scan_yields_to_backtest_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回测队列非空时扫描不 BRPOP 抢槽（回测优先）。"""
    monkeypatch.setattr(settings, "backtest_scan_yield_interval_seconds", 0.005)
    redis = _ScanWorkerFakeRedis({}, backtest_queue_len=1)
    worker = _scan_worker(_fake_scan_runner)
    worker._redis = redis  # type: ignore[assignment]  # 测试动态赋值 worker._redis 替换实现，实例属性静态类型不一致

    task = asyncio.create_task(worker._scan_consumer.run())
    await asyncio.sleep(0.05)
    worker._stop.set()
    await asyncio.wait_for(task, timeout=2)

    assert redis.brpop_calls == 0
    assert redis.pushed == []


async def test_scan_and_backtest_share_single_sandbox_slot() -> None:
    worker = _scan_worker(_fake_scan_runner)
    slot = worker._sandbox_slot
    await slot.acquire()
    entered = asyncio.Event()

    async def _second() -> None:
        async with slot:
            entered.set()

    task = asyncio.create_task(_second())
    await asyncio.sleep(0.05)
    assert not entered.is_set()
    slot.release()
    await asyncio.wait_for(task, timeout=1)
    assert entered.is_set()


async def test_scan_loop_consumes_when_backtest_queue_empty() -> None:
    result = {"candidate_count": 1, "results": [], "failures": []}

    def _ok_runner(*args: Any, **kwargs: Any) -> dict[str, Any]:
        del args, kwargs
        return result

    redis = _ScanWorkerFakeRedis({request_key(_PREFIX, _RID): _request_payload()}, scan_items=[_RID])
    worker = _scan_worker(_ok_runner)
    worker._redis = redis  # type: ignore[assignment]  # 测试动态赋值 worker._redis 替换实现，实例属性静态类型不一致

    task = asyncio.create_task(worker._scan_consumer.run())
    for _ in range(100):
        if response_key(_PREFIX, _RID) in redis.values:
            break
        await asyncio.sleep(0.01)
    worker._stop.set()
    await asyncio.wait_for(task, timeout=2)

    payload = _response(redis)
    assert payload["ok"] is True
    assert payload["result"] == result


async def test_scan_shutdown_cancels_inflight_and_writes_error() -> None:
    def _blocking(*args: Any, **kwargs: Any) -> dict[str, Any]:
        del args
        cancel_event: threading.Event = kwargs["cancel_event"]
        cancel_event.wait(5)
        raise ScanExecutionCancelled("worker 正在退出")

    redis = _ScanWorkerFakeRedis({request_key(_PREFIX, _RID): _request_payload()})
    worker = _scan_worker(_blocking)
    worker._redis = redis  # type: ignore[assignment]  # 测试动态赋值 worker._redis 替换实现，实例属性静态类型不一致

    task = asyncio.create_task(worker._scan_consumer.process_request(_RID, redis=redis))
    await asyncio.sleep(0.05)
    worker._scan_cancel.set()
    await asyncio.wait_for(task, timeout=2)

    error = _response(redis)["error"]
    assert error["status_code"] == 503
    assert error["code"] == "SCAN_UNAVAILABLE"


async def test_scan_path_does_not_touch_backtest_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """扫描不写 DB：回测状态机函数即使被替换为抛错也不应被调用。"""

    def _forbidden(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("扫描路径不得调用回测 DB 状态机")

    monkeypatch.setattr(backtest_worker, "claim_run", _forbidden)
    monkeypatch.setattr(backtest_worker, "finish_run", _forbidden)
    monkeypatch.setattr(backtest_worker, "fail_run", _forbidden)

    redis = _ScanWorkerFakeRedis({request_key(_PREFIX, _RID): _request_payload()})
    await _scan_worker(_fake_scan_runner)._scan_consumer.process_request(_RID, redis=redis)
    assert _response(redis)["ok"] is True
