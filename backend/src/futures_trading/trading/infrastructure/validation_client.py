"""strategy_validation Redis 传输适配器（API 侧）。

职责边界（设计 §6.2/INV-B2-21）：

- 只做 Redis 投递/等待/清理/超时；**不执行用户代码**、不 import runtime/sandbox；
- 连接只使用 ``VALIDATION_REDIS_URL``（validation ACL 用户），不碰默认用户；
- 先探测 worker 心跳与队列长度，worker 未启动/Redis 不可用 → UNAVAILABLE，
  队列满 → BUSY；等待超时 → TIMEOUT；响应缺失/畸形/版本不符 → PROTOCOL；
- 请求/响应均做大小与 ``schema_version`` 校验，绝不把半截 JSON 当 PASS。

异常类型由 ``strategy_dry_run_gate`` 映射为 HTTP 503/504/429/413。
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any

import redis.asyncio as redis_async
from redis.exceptions import RedisError

from ...common.settings import settings
from ...platform.validation_protocol import (
    ValidationProtocolError,
    ValidationRequest,
    decode_response,
    encode_request,
    jobs_key,
    request_key,
    response_key,
    worker_heartbeat_key,
)

logger = logging.getLogger(__name__)


class ValidationClientError(Exception):
    """validation 传输层错误基类（不携带源码/凭证）。"""

    code = "STRATEGY_DRY_RUN_UNAVAILABLE"


class ValidationUnavailable(ValidationClientError):
    """Redis 不可用、worker 未启动、worker 级错误。"""

    code = "STRATEGY_DRY_RUN_UNAVAILABLE"


class ValidationTimeout(ValidationClientError):
    """等待响应超过总预算。"""

    code = "STRATEGY_DRY_RUN_TIMEOUT"


class ValidationBusy(ValidationClientError):
    """队列已满，拒绝继续排队。"""

    code = "STRATEGY_DRY_RUN_BUSY"


class ValidationTooLarge(ValidationClientError):
    """请求超过大小上限。"""

    code = "STRATEGY_DRY_RUN_TOO_LARGE"


class ValidationProtocol(ValidationClientError):
    """响应协议不合法（版本/结构/request_id/大小）。"""

    code = "STRATEGY_DRY_RUN_UNAVAILABLE"


class RedisValidationClient:
    """基于 Redis List 的请求/响应客户端（每次调用一个短连接）。"""

    def __init__(
        self,
        *,
        redis_url: str | None = None,
        redis_client: Any | None = None,
    ) -> None:
        self._redis_url = (
            settings.validation_redis_url if redis_url is None else redis_url
        )
        self._redis_client = redis_client

    def _make_client(self) -> Any:
        if self._redis_client is not None:
            return self._redis_client
        if not self._redis_url:
            raise ValidationUnavailable(
                "validation Redis 未配置（VALIDATION_REDIS_URL 为空），拒绝 dry-run"
            )
        return redis_async.from_url(self._redis_url, decode_responses=True)

    async def submit(self, request: ValidationRequest) -> dict[str, Any]:
        """投递请求并等待结构化结果；失败按类型抛 ``ValidationClientError``。"""
        request_id = request.request_id or uuid.uuid4().hex
        if request.request_id != request_id:
            request = _with_request_id(request, request_id)
        client = self._make_client()
        prefix = settings.redis_key_prefix
        try:
            payload = encode_request(
                request, max_bytes=int(settings.validation_max_request_bytes)
            )
        except ValidationProtocolError as exc:
            await _close(client)
            raise ValidationTooLarge(str(exc)) from exc

        try:
            await client.ping()
            await self._ensure_worker_alive(client, prefix)
            await self._ensure_queue_available(client, prefix)
            await client.set(
                request_key(prefix, request_id),
                payload,
                ex=max(1, int(settings.validation_request_ttl_seconds)),
            )
            await client.lpush(jobs_key(prefix), request_id)
            raw = await self._wait_for_response(client, prefix, request_id)
            response = decode_response(
                raw,
                request_id=request_id,
                max_bytes=int(settings.validation_max_response_bytes),
            )
            await _cleanup_quietly(client, prefix, request_id)
            if response.error is not None:
                message = str(response.error.get("message") or "validation worker 失败")
                raise ValidationUnavailable(message)
            result = response.result or {}
            return result
        except ValidationClientError:
            raise
        except ValidationProtocolError as exc:
            raise ValidationProtocol(str(exc)) from exc
        except (TimeoutError, RedisError, OSError) as exc:
            raise ValidationUnavailable(f"validation Redis 不可用：{exc}") from exc
        finally:
            await _close(client)

    async def _ensure_worker_alive(self, client: Any, prefix: str) -> None:
        if not await client.exists(worker_heartbeat_key(prefix)):
            raise ValidationUnavailable(
                "strategy_validation worker 未启动或心跳缺失，拒绝 dry-run"
            )

    async def _ensure_queue_available(self, client: Any, prefix: str) -> None:
        max_queue = max(1, int(settings.validation_max_queue))
        pending = int(await client.llen(jobs_key(prefix)))
        if pending < max_queue:
            return
        # 设计 §5.5：短暂等待后仍满才 429，避免瞬时峰值误拒绝。
        await asyncio.sleep(max(0.0, float(settings.validation_busy_wait_seconds)))
        pending = int(await client.llen(jobs_key(prefix)))
        if pending >= max_queue:
            raise ValidationBusy(
                f"validation 队列已满（{pending}/{max_queue}），请稍后重试"
            )

    async def _wait_for_response(
        self, client: Any, prefix: str, request_id: str
    ) -> str:
        deadline = time.monotonic() + max(
            0.1, float(settings.validation_wait_timeout_seconds)
        )
        poll = max(0.0, float(settings.validation_poll_interval_seconds))
        resp_key = response_key(prefix, request_id)
        while True:
            raw = await client.get(resp_key)
            if raw is not None:
                return str(raw)
            if time.monotonic() >= deadline:
                # 请求 key 交给 TTL；主动清理避免 worker 迟到执行。
                await _delete_quietly(client, request_key(prefix, request_id))
                if not await client.exists(worker_heartbeat_key(prefix)):
                    raise ValidationUnavailable(
                        "validation worker 在等待期间停止，dry-run 未完成"
                    )
                raise ValidationTimeout("dry-run 等待超时，worker 未在预算内返回")
            await asyncio.sleep(poll)


def _with_request_id(
    request: ValidationRequest, request_id: str
) -> ValidationRequest:
    """request_id 为空时补一个（数据类 frozen，重建实例）。"""
    data = request.to_payload()
    data["request_id"] = request_id
    return ValidationRequest.from_payload(data)


async def _cleanup_quietly(client: Any, prefix: str, request_id: str) -> None:
    # 清理失败不影响已拿到的结果；TTL 兜底，只告警。
    await _delete_quietly(client, response_key(prefix, request_id))
    await _delete_quietly(client, request_key(prefix, request_id))


async def _delete_quietly(client: Any, key: str) -> None:
    try:
        await client.delete(key)
    except Exception as exc:  # noqa: BLE001 - 清理失败由 TTL 兜底
        logger.warning("validation key 清理失败 %s: %s", key, exc)


async def _close(client: Any) -> None:
    try:
        await client.aclose()
    except Exception as exc:  # noqa: BLE001 - 关闭失败不影响主结果
        logger.warning("validation Redis 连接关闭失败: %s", exc)


__all__ = [
    "RedisValidationClient",
    "ValidationBusy",
    "ValidationClientError",
    "ValidationProtocol",
    "ValidationTimeout",
    "ValidationTooLarge",
    "ValidationUnavailable",
]
