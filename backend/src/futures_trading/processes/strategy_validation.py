"""strategy_validation：策略 dry-run 独立常驻 worker（设计 B1）。

职责与边界：
- 只从 Redis 队列 ``{prefix}:validation:jobs`` 取 ``request_id``，读取
  ``validation:req:<id>`` → 执行唯一编排 ``strategy_dry_run.run_dry_run`` →
  写 ``validation:resp:<id>`` → 删除请求 key；不写任何其他前缀。
- **不 import/连接 DB、CTP、trade_gateway、strategy_core/supervisor**，不读交易
  账号凭证；compose 不给 ``env_file``/``DATABASE_URL``。
- 全局并发由 ``asyncio.Semaphore`` 限制（默认 2）；心跳沿用 ``ProcessBase`` 的
  ``{prefix}:proc:strategy_validation:hb``（ACL 已放行）。
- 启动清理队列中请求 key 已过期的残留 job；坏请求写错误响应，绝不静默当 PASS。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from typing import Any

from redis.exceptions import RedisError
from redis.exceptions import TimeoutError as RedisTimeoutError

from ..common.settings import settings
from ..platform.validation_protocol import (
    SCHEMA_VERSION,
    ValidationProtocolError,
    ValidationResponse,
    decode_request,
    encode_response,
    jobs_key,
    processing_key,
    request_key,
    response_key,
)
from ..trading.application.strategy.dry_run.strategy_dry_run import (
    STRATEGY_DRY_RUN_UNAVAILABLE,
    DryRunLimits,
    DryRunResult,
    run_dry_run,
)
from .base import ProcessBase

BRPOP_TIMEOUT_SECONDS = 5
DryRunRunner = Callable[..., Awaitable[DryRunResult]]


class StrategyValidationWorker(ProcessBase):
    """常驻 validation worker：消费请求、限制并发、写结果/心跳。"""

    name = "strategy_validation"

    def __init__(self, *, runner: DryRunRunner | None = None) -> None:
        super().__init__()
        self._runner: DryRunRunner = runner or run_dry_run

    async def _run(self) -> None:
        assert self._redis is not None
        await self._startup_cleanup(self._redis)
        semaphore = asyncio.Semaphore(max(1, int(settings.validation_concurrency)))
        tasks: set[asyncio.Task[None]] = set()
        self.logger.info("策略 dry-run worker 就绪，等待 %s", jobs_key(settings.redis_key_prefix))
        try:
            while not self.stopped:
                await semaphore.acquire()
                try:
                    item = await self._redis.brpop(
                        jobs_key(settings.redis_key_prefix),
                        timeout=BRPOP_TIMEOUT_SECONDS,
                    )
                except RedisTimeoutError:
                    semaphore.release()
                    continue
                except RedisError as exc:
                    semaphore.release()
                    self.logger.warning("读取 validation 队列失败: %s", exc)
                    await asyncio.sleep(1)
                    continue
                if item is None:
                    semaphore.release()
                    continue
                request_id = str(item[1])
                task = asyncio.create_task(
                    self._run_one(self._redis, request_id, semaphore)
                )
                tasks.add(task)
                task.add_done_callback(tasks.discard)
        finally:
            for task in list(tasks):
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_one(
        self, redis: Any, request_id: str, semaphore: asyncio.Semaphore
    ) -> None:
        try:
            await self.process_request(request_id, redis=redis)
        finally:
            semaphore.release()

    async def process_request(self, request_id: str, *, redis: Any | None = None) -> None:
        """处理单个请求；测试可注入 fake redis，生产用 ``self._redis``。"""
        client = redis if redis is not None else self._redis
        assert client is not None
        prefix = settings.redis_key_prefix
        req_key = request_key(prefix, request_id)
        raw = await client.get(req_key)
        if raw is None:
            # 请求已过期/被 API 清理；不写 PASS，API 会按超时 fail-closed。
            self.logger.warning("validation 请求 %s 已过期或缺失，跳过", request_id)
            return
        try:
            request = decode_request(
                raw, max_bytes=int(settings.validation_max_request_bytes)
            )
        except ValidationProtocolError as exc:
            await self._write_error(client, prefix, request_id, str(exc))
            await self._delete_quietly(client, req_key)
            return
        if request.request_id != request_id:
            await self._write_error(
                client, prefix, request_id, "请求 request_id 与队列消息不一致"
            )
            await self._delete_quietly(client, req_key)
            return
        started = asyncio.get_running_loop().time()
        try:
            result = await self._runner(
                limits=DryRunLimits(
                    total_seconds=max(0.1, float(settings.validation_total_timeout_seconds)),
                    event_seconds=max(0.1, float(settings.validation_event_timeout_seconds)),
                ),
                sample_profile=request.sample_profile,
                instance_id=request.instance_id or "dry-run",
                kind=request.kind,
                plan=request.plan,
                ir=request.ir,
                source_code=request.source_code,
                code_entrypoints=request.code_entrypoints,
                params_schema=request.params_schema,
                params=request.params,
                runtime_config=request.runtime_config,
                expected_plan_hash=request.expected_plan_hash,
                expected_compiled_hash=request.expected_compiled_hash,
                expected_code_hash=request.expected_code_hash,
                account_id=request.account_id,
                initial_capital=request.initial_capital,
                risk_per_trade_pct=request.risk_per_trade_pct,
            )
        except Exception as exc:  # noqa: BLE001 - worker 级失败必须显式回传，不能静默
            self.logger.exception("validation 请求 %s 执行异常", request_id)
            await self._write_error(
                client,
                prefix,
                request_id,
                f"validation worker 执行异常：{type(exc).__name__}",
            )
            await self._delete_quietly(client, req_key)
            return
        duration_ms = int((asyncio.get_running_loop().time() - started) * 1000)
        response = ValidationResponse(
            request_id=request.request_id,
            ok=result.ok,
            result=result.to_dict(),
            schema_version=SCHEMA_VERSION,
        )
        try:
            await client.set(
                response_key(prefix, request_id),
                encode_response(
                    response,
                    max_bytes=int(settings.validation_max_response_bytes),
                ),
                ex=max(1, int(settings.validation_response_ttl_seconds)),
            )
        except Exception as exc:  # noqa: BLE001 - 写响应失败由 API 超时兜底
            self.logger.error("validation 请求 %s 响应写入失败: %s", request_id, exc)
        finally:
            await self._delete_quietly(client, req_key)
        self.logger.info(
            "validation 请求 %s 完成 ok=%s duration_ms=%s",
            request_id,
            result.ok,
            duration_ms,
        )

    async def _write_error(
        self, redis: Any, prefix: str, request_id: str, message: str
    ) -> None:
        response = ValidationResponse(
            request_id=request_id,
            ok=False,
            error={
                "code": STRATEGY_DRY_RUN_UNAVAILABLE,
                "message": message,
            },
            schema_version=SCHEMA_VERSION,
        )
        with contextlib.suppress(Exception):
            await redis.set(
                response_key(prefix, request_id),
                encode_response(
                    response,
                    max_bytes=int(settings.validation_max_response_bytes),
                ),
                ex=max(1, int(settings.validation_response_ttl_seconds)),
            )

    async def _delete_quietly(self, redis: Any, key: str) -> None:
        with contextlib.suppress(Exception):
            await redis.delete(key)

    async def _startup_cleanup(self, redis: Any) -> None:
        """启动清理：队列中请求 key 已过期的 job 与旧 processing 残留。"""
        prefix = settings.redis_key_prefix
        with contextlib.suppress(Exception):
            await redis.delete(processing_key(prefix))
        try:
            queued = await redis.lrange(jobs_key(prefix), 0, -1)
        except Exception as exc:  # noqa: BLE001 - Redis 抖动不阻塞启动
            self.logger.warning("validation 启动清理读取队列失败: %s", exc)
            return
        stale = 0
        for item in queued:
            request_id = str(item)
            try:
                if not await redis.exists(request_key(prefix, request_id)):
                    await redis.lrem(jobs_key(prefix), 0, request_id)
                    stale += 1
            except Exception as exc:  # noqa: BLE001 - 单条清理失败不阻塞
                self.logger.warning("validation 残留 job %s 清理失败: %s", request_id, exc)
        if stale:
            self.logger.warning("validation 启动清理了 %d 个过期请求 job", stale)


def main() -> None:
    StrategyValidationWorker().run()


if __name__ == "__main__":  # pragma: no cover
    main()


__all__ = ["StrategyValidationWorker", "main"]
