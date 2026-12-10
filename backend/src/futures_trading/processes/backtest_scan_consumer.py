"""backtest_worker 的参数扫描消费子模块（S8b）。

从 ``backtest_worker`` 拆出，保持 worker 主循环只负责回测；本模块：

- 独立 task 消费 ``{prefix}:backtest:scan:jobs``；
- **回测优先**：回测队列非空时不 BRPOP 扫描队列；取到请求后再次确认，非空则
  放回，扫描不抢共享沙箱槽；
- 与回测共享**容量 1** 的沙箱执行槽（由 worker 注入 Semaphore）；
- 按请求 ``raw.strategy_kind`` 分流：``CODE → run_sandboxed_scan``（bwrap）、
  ``IR → run_ir_scan``（worker 线程内纯数据执行）；未知/缺失 kind 写 503
  ``SCAN_PROTOCOL_INVALID``，不猜测策略类型；
- 扫描在 ``asyncio.to_thread(runner, ...)`` 执行，超时/关闭通过 deadline +
  threading.Event 传递（CODE 终止沙箱子进程，IR 在候选/引擎检查点协作退出）；
- 成功/失败都写协议响应（失败带 ``status_code``，API 据此 fail-closed），
  不写 DB、不重试。

扫描请求只承载 ``raw + cost_snapshot``；本模块不向沙箱传任何凭证。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from collections.abc import Callable
from time import monotonic
from typing import Any

from redis.exceptions import TimeoutError as RedisTimeoutError

from ..common.settings import settings
from ..platform.backtest_scan_protocol import (
    SCHEMA_VERSION,
    BacktestScanProtocolError,
    ScanJobResponse,
    decode_request,
    encode_response,
    jobs_key,
    request_key,
    response_key,
)
from ..platform.sandbox import SandboxUnavailable
from ..trading.application.strategy.backtest.backtest_service import QUEUE_KEY
from ..trading.application.strategy.backtest.scan import (
    ScanExecutionCancelled,
    ScanExecutionTimeout,
    ScanRequestError,
    run_sandboxed_scan,
)
from ..trading.application.strategy.backtest.scan_ir import run_ir_scan

BRPOP_TIMEOUT_SECONDS = 5

# 扫描执行器类型：默认 CODE=run_sandboxed_scan、IR=run_ir_scan；
# 测试注入 fake 避免真的 spawn bwrap / 重放行情。
ScanRunner = Callable[..., dict[str, Any]]
RedisProvider = Callable[[], Any | None]
StoppedCheck = Callable[[], bool]

_SCAN_KINDS = frozenset({"CODE", "IR"})


class BacktestScanConsumer:
    """消费扫描队列；由 ``BacktestWorker`` 注入 redis/槽/取消信号/日志。"""

    def __init__(
        self,
        *,
        redis_provider: RedisProvider,
        slot: asyncio.Semaphore,
        cancel_event: threading.Event,
        logger: logging.Logger,
        is_stopped: StoppedCheck,
        runner: ScanRunner | None = None,
        ir_runner: ScanRunner | None = None,
    ) -> None:
        self._redis_provider = redis_provider
        self._slot = slot
        self._cancel = cancel_event
        self._logger = logger
        self._is_stopped = is_stopped
        self._runner: ScanRunner = runner or run_sandboxed_scan
        self._ir_runner: ScanRunner = ir_runner or run_ir_scan

    async def run(self) -> None:
        """循环消费扫描队列，直到 worker 停止。"""
        prefix = settings.redis_key_prefix
        jobs = jobs_key(prefix)
        self._logger.info("扫描消费就绪，等待 %s", jobs)
        while not self._is_stopped():
            client = self._redis_provider()
            if client is None:
                await asyncio.sleep(1)
                continue
            try:
                if await self._backtest_queue_pending(client):
                    await asyncio.sleep(
                        max(0.0, float(settings.backtest_scan_yield_interval_seconds))
                    )
                    continue
                item = await client.brpop(jobs, timeout=BRPOP_TIMEOUT_SECONDS)
            except RedisTimeoutError:
                continue
            except Exception as exc:  # noqa: BLE001 - Redis 抖动不退出进程
                self._logger.warning("读取扫描队列失败: %s", exc)
                await asyncio.sleep(1)
                continue
            if item is None:
                continue
            request_id = str(item[1])
            # BRPOP 期间回测任务可能已入队：放回队列，扫描不抢槽（回测优先）。
            if await self._backtest_queue_pending(client):
                await self._requeue_scan(client, jobs, request_id)
                continue
            try:
                async with self._slot:
                    await self.process_request(request_id, redis=client)
            except Exception as exc:  # noqa: BLE001 - 单请求异常不杀扫描循环
                self._logger.warning("扫描请求 %s 处理异常: %s", request_id, exc)

    async def _backtest_queue_pending(self, redis: Any) -> bool:
        """回测队列是否非空；读取失败时保守让位（回测优先）。"""
        try:
            return int(await redis.llen(QUEUE_KEY)) > 0
        except Exception as exc:  # noqa: BLE001 - 长度读取失败不阻塞扫描循环
            self._logger.warning("读取回测队列长度失败: %s", exc)
            return True

    async def _requeue_scan(self, redis: Any, jobs: str, request_id: str) -> None:
        """把未执行的扫描请求放回队列，避免回测等待期间丢失。"""
        try:
            await redis.lpush(jobs, request_id)
        except Exception as exc:  # noqa: BLE001 - 回填失败由请求 TTL 兜底
            self._logger.error("扫描请求 %s 回填队列失败: %s", request_id, exc)

    async def process_request(
        self, request_id: str, *, redis: Any | None = None
    ) -> None:
        """处理单个扫描请求；测试可注入 fake redis / runner。"""
        client = redis if redis is not None else self._redis_provider()
        if client is None:
            return
        prefix = settings.redis_key_prefix
        req_key = request_key(prefix, request_id)
        raw = await client.get(req_key)
        if raw is None:
            # 请求已过期/被 API 清理；不写结果，API 会按超时 fail-closed。
            self._logger.warning("扫描请求 %s 已过期或缺失，跳过", request_id)
            return
        try:
            request = decode_request(
                raw, max_bytes=int(settings.backtest_scan_max_request_bytes)
            )
        except BacktestScanProtocolError as exc:
            await self._write_error(
                client, prefix, request_id, 503, "SCAN_PROTOCOL_INVALID", str(exc)
            )
            await self._delete_quietly(client, req_key)
            return
        if request.request_id != request_id:
            await self._write_error(
                client,
                prefix,
                request_id,
                503,
                "SCAN_PROTOCOL_INVALID",
                "请求 request_id 与队列消息不一致",
            )
            await self._delete_quietly(client, req_key)
            return
        kind = str(request.raw.get("strategy_kind") or "")
        if kind not in _SCAN_KINDS:
            # 旧在途请求/协议损坏：不猜测策略类型，API 按 503 fail-closed。
            await self._write_error(
                client,
                prefix,
                request_id,
                503,
                "SCAN_PROTOCOL_INVALID",
                f"扫描请求 strategy_kind 缺失或未知：{kind or '-'}",
            )
            await self._delete_quietly(client, req_key)
            return
        runner = self._ir_runner if kind == "IR" else self._runner
        started = monotonic()
        try:
            result = await asyncio.to_thread(
                runner,
                request.raw,
                request.cost_snapshot,
                exec_timeout_seconds=max(
                    0.1, float(settings.backtest_scan_exec_timeout_seconds)
                ),
                cancel_event=self._cancel,
            )
        except ScanExecutionTimeout as exc:
            await self._write_error(
                client, prefix, request_id, 504, "SCAN_EXEC_TIMEOUT", str(exc)
            )
        except ScanExecutionCancelled as exc:
            await self._write_error(
                client,
                prefix,
                request_id,
                503,
                "SCAN_UNAVAILABLE",
                f"backtest_worker 正在关闭：{exc}",
            )
        except SandboxUnavailable as exc:
            await self._write_error(
                client,
                prefix,
                request_id,
                503,
                "SCAN_UNAVAILABLE",
                f"扫描沙箱不可用：{exc}",
            )
        except ScanRequestError as exc:
            await self._write_error(
                client,
                prefix,
                request_id,
                exc.status_code,
                exc.code,
                exc.message,
                context=exc.context,
            )
        except Exception as exc:  # noqa: BLE001 - worker 级失败必须显式回传
            self._logger.exception("扫描请求 %s 执行异常", request_id)
            await self._write_error(
                client,
                prefix,
                request_id,
                503,
                "SCAN_UNAVAILABLE",
                f"扫描执行异常：{type(exc).__name__}",
            )
        else:
            await self._write_result(client, prefix, request_id, result)
            duration_ms = int((monotonic() - started) * 1000)
            self._logger.info(
                "扫描请求 %s 完成 duration_ms=%s", request_id, duration_ms
            )
        finally:
            await self._delete_quietly(client, req_key)

    async def stop(self, task: asyncio.Task[None]) -> None:
        """停止领取新扫描，并让在途扫描尽快终止（尽量写错误响应）。"""
        self._cancel.set()
        grace = max(1.0, float(settings.backtest_scan_shutdown_grace_seconds))
        try:
            await asyncio.wait_for(task, timeout=grace)
        except TimeoutError:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        except asyncio.CancelledError:
            task.cancel()
            raise
        except Exception as exc:  # noqa: BLE001 - 扫描任务异常不阻塞 worker 退出
            self._logger.warning("扫描消费任务异常退出: %s", exc)

    async def _write_result(
        self, client: Any, prefix: str, request_id: str, result: dict[str, Any]
    ) -> None:
        response = ScanJobResponse(
            request_id=request_id,
            ok=True,
            result=result,
            schema_version=SCHEMA_VERSION,
        )
        await self._set_response(client, prefix, request_id, response)

    async def _write_error(
        self,
        client: Any,
        prefix: str,
        request_id: str,
        status_code: int,
        code: str,
        message: str,
        *,
        context: dict[str, Any] | None = None,
    ) -> None:
        response = ScanJobResponse(
            request_id=request_id,
            ok=False,
            error={
                "status_code": status_code,
                "code": code,
                "message": message,
                "context": dict(context or {}),
            },
            schema_version=SCHEMA_VERSION,
        )
        await self._set_response(client, prefix, request_id, response)

    async def _set_response(
        self, client: Any, prefix: str, request_id: str, response: ScanJobResponse
    ) -> None:
        # 写响应失败由 API 等待超时兜底，不杀进程；但必须留日志便于排障。
        try:
            await client.set(
                response_key(prefix, request_id),
                encode_response(
                    response,
                    max_bytes=int(settings.backtest_scan_max_response_bytes),
                ),
                ex=max(1, int(settings.backtest_scan_response_ttl_seconds)),
            )
        except Exception as exc:  # noqa: BLE001 - 写响应失败由 API 超时兜底，不杀进程
            self._logger.error(
                "扫描响应写入失败 request=%s ok=%s: %s",
                request_id,
                response.ok,
                exc,
            )

    async def _delete_quietly(self, client: Any, key: str) -> None:
        with contextlib.suppress(Exception):
            await client.delete(key)


__all__ = ["BRPOP_TIMEOUT_SECONDS", "BacktestScanConsumer", "ScanRunner"]
