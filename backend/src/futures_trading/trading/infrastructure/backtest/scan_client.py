"""回测参数扫描 Redis 传输适配器（API 侧）。

职责边界（S8b / INV-SCAN-01/03/08）：

- 只做 Redis 投递/等待/清理/超时/心跳/队列上限；**不执行用户代码**，
  不 import runtime/sandbox，不 spawn bwrap；
- 复用默认 ``REDIS_URL`` 与 ``REDIS_KEY_PREFIX``（不新增 ACL 用户）；
- 先探测 ``backtest_worker`` 心跳与扫描队列长度：worker 未启动/Redis 不可用
  → ``ScanUnavailable``（503），队列满 → ``ScanBusy``（429），等待超时 →
  ``ScanTimeout``（504），响应缺失/畸形/版本不符 → ``ScanProtocol``（503），
  请求过大 → ``ScanTooLarge``（413）；
- worker 返回结构化失败时抛 ``ScanExecutionFailed``（携带 worker 给出的
  status/code/context，例如 422 全部候选失败、504 执行超时），绝不返回空结果。

异常由 ``application.strategy.backtest.scan_dispatch`` 统一映射为 HTTP 语义。
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Mapping
from typing import Any

import redis.asyncio as redis_async
from redis.exceptions import RedisError

from ....common.settings import settings
from ....platform.backtest_scan_protocol import (
    BacktestScanProtocolError,
    ScanJobRequest,
    decode_response,
    encode_request,
    jobs_key,
    request_key,
    response_key,
    worker_heartbeat_key,
)

logger = logging.getLogger(__name__)


class ScanClientError(Exception):
    """扫描投递传输层错误基类（不携带源码/凭证）。"""

    code = "SCAN_UNAVAILABLE"


class ScanUnavailable(ScanClientError):
    """Redis 不可用、worker 未启动/心跳缺失、worker 级错误。"""

    code = "SCAN_UNAVAILABLE"


class ScanTimeout(ScanClientError):
    """等待响应超过总预算。"""

    code = "SCAN_TIMEOUT"


class ScanBusy(ScanClientError):
    """扫描队列已满，拒绝继续排队。"""

    code = "SCAN_BUSY"


class ScanTooLarge(ScanClientError):
    """请求超过大小上限。"""

    code = "SCAN_TOO_LARGE"


class ScanProtocol(ScanClientError):
    """响应协议不合法（版本/结构/request_id/大小）。"""

    code = "SCAN_PROTOCOL_INVALID"


class ScanExecutionFailed(Exception):
    """worker 明确返回的扫描失败（不做 HTTP 猜测，使用 worker 给出的状态码）。"""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        context: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.context = dict(context or {})


class RedisScanClient:
    """基于 Redis List 的扫描请求/响应客户端（每次调用一个短连接）。"""

    def __init__(
        self,
        *,
        redis_url: str | None = None,
        redis_client: Any | None = None,
    ) -> None:
        self._redis_url = settings.redis_url if redis_url is None else redis_url
        self._redis_client = redis_client

    def _make_client(self) -> Any:
        if self._redis_client is not None:
            return self._redis_client
        if not self._redis_url:
            raise ScanUnavailable("扫描 Redis 未配置（REDIS_URL 为空），拒绝扫描")
        return redis_async.from_url(self._redis_url, decode_responses=True)

    async def submit(
        self, raw: Mapping[str, Any], cost_snapshot: Mapping[str, Any]
    ) -> dict[str, Any]:
        """投递扫描请求并等待结构化结果；失败按类型抛 ``ScanClientError``。"""
        request_id = uuid.uuid4().hex
        request = ScanJobRequest(
            request_id=request_id,
            raw=dict(raw),
            cost_snapshot=dict(cost_snapshot),
        )
        client = self._make_client()
        prefix = settings.redis_key_prefix
        try:
            payload = encode_request(
                request, max_bytes=int(settings.backtest_scan_max_request_bytes)
            )
        except BacktestScanProtocolError as exc:
            await _close(client)
            raise ScanTooLarge(str(exc)) from exc

        try:
            await client.ping()
            await self._ensure_worker_alive(client, prefix)
            await self._ensure_queue_available(client, prefix)
            await client.set(
                request_key(prefix, request_id),
                payload,
                ex=max(1, int(settings.backtest_scan_request_ttl_seconds)),
            )
            await client.lpush(jobs_key(prefix), request_id)
            raw_response = await self._wait_for_response(client, prefix, request_id)
            response = decode_response(
                raw_response,
                request_id=request_id,
                max_bytes=int(settings.backtest_scan_max_response_bytes),
            )
            await _cleanup_quietly(client, prefix, request_id)
            if not response.ok:
                raise _execution_error(response.error or {})
            return response.result or {}
        except ScanClientError:
            raise
        except asyncio.CancelledError:
            # 客户端断开/请求取消：删除请求 key，避免 worker 迟到执行；响应由 TTL 回收。
            await _delete_quietly(client, request_key(prefix, request_id))
            raise
        except BacktestScanProtocolError as exc:
            raise ScanProtocol(str(exc)) from exc
        except (TimeoutError, RedisError, OSError) as exc:
            raise ScanUnavailable(f"扫描 Redis 不可用：{exc}") from exc
        finally:
            await _close(client)

    async def _ensure_worker_alive(self, client: Any, prefix: str) -> None:
        if not await client.exists(worker_heartbeat_key(prefix)):
            raise ScanUnavailable(
                "backtest_worker 未启动或心跳缺失，拒绝扫描"
            )

    async def _ensure_queue_available(self, client: Any, prefix: str) -> None:
        max_queue = max(1, int(settings.backtest_scan_max_queue))
        pending = int(await client.llen(jobs_key(prefix)))
        if pending < max_queue:
            return
        # 短暂等待后仍满才 429，避免瞬时峰值误拒绝。
        await asyncio.sleep(max(0.0, float(settings.backtest_scan_busy_wait_seconds)))
        pending = int(await client.llen(jobs_key(prefix)))
        if pending >= max_queue:
            raise ScanBusy(f"扫描队列已满（{pending}/{max_queue}），请稍后重试")

    async def _wait_for_response(
        self, client: Any, prefix: str, request_id: str
    ) -> str:
        deadline = time.monotonic() + max(
            0.1, float(settings.backtest_scan_wait_timeout_seconds)
        )
        poll = max(0.0, float(settings.backtest_scan_poll_interval_seconds))
        resp_key = response_key(prefix, request_id)
        while True:
            raw = await client.get(resp_key)
            if raw is not None:
                return str(raw)
            if time.monotonic() >= deadline:
                # 删除请求 key，避免 worker 迟到执行；TTL 仅兜底。
                await _delete_quietly(client, request_key(prefix, request_id))
                if not await client.exists(worker_heartbeat_key(prefix)):
                    raise ScanUnavailable(
                        "backtest_worker 在等待期间停止，扫描未完成"
                    )
                raise ScanTimeout("扫描等待超时，worker 未在预算内返回")
            await asyncio.sleep(poll)


def _execution_error(error: Mapping[str, Any]) -> ScanExecutionFailed:
    status = error.get("status_code")
    status_code = status if isinstance(status, int) and status >= 400 else 503
    code = str(error.get("code") or "SCAN_UNAVAILABLE")
    message = str(error.get("message") or "扫描 worker 执行失败")
    context = error.get("context")
    return ScanExecutionFailed(
        status_code,
        code,
        message,
        context=context if isinstance(context, dict) else None,
    )


async def _cleanup_quietly(client: Any, prefix: str, request_id: str) -> None:
    # 清理失败不影响已拿到的结果；TTL 兜底，只告警。
    await _delete_quietly(client, response_key(prefix, request_id))
    await _delete_quietly(client, request_key(prefix, request_id))


async def _delete_quietly(client: Any, key: str) -> None:
    try:
        await client.delete(key)
    except Exception as exc:  # noqa: BLE001 - 清理失败由 TTL 兜底
        logger.warning("扫描 key 清理失败 %s: %s", key, exc)


async def _close(client: Any) -> None:
    try:
        await client.aclose()
    except Exception as exc:  # noqa: BLE001 - 关闭失败不影响主结果
        logger.warning("扫描 Redis 连接关闭失败: %s", exc)


__all__ = [
    "RedisScanClient",
    "ScanBusy",
    "ScanClientError",
    "ScanExecutionFailed",
    "ScanProtocol",
    "ScanTimeout",
    "ScanTooLarge",
    "ScanUnavailable",
]
