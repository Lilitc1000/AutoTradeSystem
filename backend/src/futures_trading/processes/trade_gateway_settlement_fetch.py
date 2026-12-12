"""trade_gateway 结算拉取只读通道 mixin：请求处理、查询与结果回传。

从 ``processes/trade_gateway.py`` 拆出（LF7-C）。只迁移定义，方法体逐字
保留：复用现有交易会话的只读结算单查询、inflight/semaphore 串行上限、
短 TTL 结果 key 与完成通知；不落库、不建会话、不降级直连。不定义
``__init__``/``super()``。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping
from typing import Any, cast

import redis.asyncio as redis_async

from ..common.settings import settings
from .trade_gateway_helpers import (
    SETTLEMENT_FETCH_DONE_CHANNEL,
    SETTLEMENT_FETCH_REQUEST_CHANNEL,
    SETTLEMENT_FETCH_RESULT_KEY,
    SETTLEMENT_FETCH_RESULT_TTL_SECONDS,
    SETTLEMENT_FETCH_RETRY_SECONDS,
    SETTLEMENT_FETCH_TIMEOUT_SECONDS,
)
from .trade_gateway_support import GatewaySession

logger = logging.getLogger(__package__ + ".trade_gateway")


class _SettlementFetchBase:
    logger: logging.Logger
    _stopping: bool
    _stop: asyncio.Event
    _bus: Any
    _settlement_fetch_redis: Any
    _settlement_fetch_inflight: int
    _settlement_fetch_semaphore: asyncio.Semaphore


class SettlementFetchMixin(_SettlementFetchBase):
    async def _settlement_fetch_loop(self, sessions: dict[int, GatewaySession]) -> None:
        """结算单拉取只读通道（独立 task，异常隔离）。

        只消费 ``settlement.fetch.request``：有会话 → 复用该账号 worker
        查询结算单 → 结果写短 TTL key + publish 完成；会话不存在 → ``NO_SESSION``，
        会话存在但 worker 未就绪（drain/重连中）→ ``SESSION_NOT_READY``。
        **不落库、不建会话、不降级直连**；任何异常都在本循环内吞掉并重订阅，
        不得影响订单消费/对账/快照（INV-S3-02 的反面）。
        """
        while not self._stopping and not self._stop.is_set():
            bus = self._bus
            if bus is None:
                return
            client = self._settlement_fetch_redis or redis_async.from_url(settings.redis_url, decode_responses=True)
            own_client = self._settlement_fetch_redis is None
            try:
                self.logger.info("结算单拉取只读通道已启动（复用现有交易会话）")
                async for _channel, payload in bus.subscribe(SETTLEMENT_FETCH_REQUEST_CHANNEL):
                    if self._stopping or self._stop.is_set():
                        break
                    try:
                        await self._handle_settlement_fetch_request(sessions, payload, bus=bus, client=client)
                    except Exception as exc:  # noqa: BLE001 - 单请求隔离，不拖垮 gateway
                        self.logger.warning(
                            "结算单拉取请求处理失败（已隔离，不影响订单/对账）：%s",
                            exc,
                        )
                # 订阅流正常结束（Redis 关闭/测试替身耗尽）：退出，避免空转重订阅。
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - Redis/订阅异常：退避重连
                self.logger.warning(
                    "结算单拉取只读通道异常，%.0fs 后重试：%s",
                    SETTLEMENT_FETCH_RETRY_SECONDS,
                    exc,
                )
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=SETTLEMENT_FETCH_RETRY_SECONDS)
                except TimeoutError:
                    continue
            finally:
                if own_client:
                    await client.aclose()

    async def _handle_settlement_fetch_request(
        self,
        sessions: dict[int, GatewaySession],
        payload: Mapping[str, Any],
        *,
        bus: Any,
        client: Any,
    ) -> None:
        """处理一次只读结算单拉取请求；成功/失败都写结果 key + 完成通知。"""
        job_id = str(payload.get("job_id") or "").strip()
        request_id = payload.get("request_id")
        trading_day = str(payload.get("trading_day") or "").strip()
        try:
            raw_account = payload.get("account_id")
            if raw_account in (None, "") or not job_id:
                raise ValueError("缺少 job_id/account_id")
            account_id = int(str(raw_account))
        except (TypeError, ValueError):
            # 缺 job_id 时没有结果 key，但仍发布 INVALID_REQUEST 完成通知，
            # 不能让 fetcher 只能超时（INV-S3-15 失败不静默）。
            await self._finish_settlement_fetch(
                job_id=job_id,
                account_id=None,
                trading_day=trading_day,
                request_id=request_id,
                error_code="INVALID_REQUEST",
                bus=bus,
                client=client,
            )
            return
        # job 的 DATE/ISO 不得原样进 char[9]：网关入口只接受 YYYYMMDD。
        if trading_day and (len(trading_day) != 8 or not trading_day.isdigit()):
            await self._finish_settlement_fetch(
                job_id=job_id,
                account_id=account_id,
                trading_day=trading_day,
                request_id=request_id,
                error_code="INVALID_REQUEST",
                bus=bus,
                client=client,
            )
            return
        session = sessions.get(account_id)
        # 会话不存在才是 NO_SESSION（fetcher 据此判定可否降级直连）。
        if session is None:
            await self._finish_settlement_fetch(
                job_id=job_id,
                account_id=account_id,
                trading_day=trading_day,
                request_id=request_id,
                error_code="NO_SESSION",
                bus=bus,
                client=client,
            )
            return
        # 会话存在但 worker 未就绪（drain/重连中）必须与 NO_SESSION 区分：
        # 否则 fetcher 会误判“无会话”而降级 D，20s 内二次登录互踢。
        if not bool(getattr(session.gateway, "ready", True)):
            await self._finish_settlement_fetch(
                job_id=job_id,
                account_id=account_id,
                trading_day=trading_day,
                request_id=request_id,
                error_code="SESSION_NOT_READY",
                bus=bus,
                client=client,
            )
            return

        self._settlement_fetch_inflight += 1
        try:
            async with self._settlement_fetch_semaphore:
                result = await asyncio.wait_for(
                    self._query_settlement(session, trading_day),
                    timeout=SETTLEMENT_FETCH_TIMEOUT_SECONDS,
                )
        except TimeoutError:
            await self._finish_settlement_fetch(
                job_id=job_id,
                account_id=account_id,
                trading_day=trading_day,
                request_id=request_id,
                error_code="TIMEOUT",
                bus=bus,
                client=client,
            )
            return
        except Exception as exc:  # noqa: BLE001 - 查询失败只影响本次请求
            self.logger.warning(
                "账号 %s 结算单查询失败 job=%s：%s（不重建 worker、不影响订单路径）",
                account_id,
                job_id,
                exc,
            )
            await self._finish_settlement_fetch(
                job_id=job_id,
                account_id=account_id,
                trading_day=trading_day,
                request_id=request_id,
                error_code="QUERY_FAILED",
                bus=bus,
                client=client,
            )
            return
        finally:
            self._settlement_fetch_inflight -= 1

        status = str(result.get("status") or "ok")
        if status != "ok":
            await self._finish_settlement_fetch(
                job_id=job_id,
                account_id=account_id,
                trading_day=trading_day,
                request_id=request_id,
                error_code={
                    "empty": "EMPTY",
                    "too_large": "TOO_LARGE",
                    "decode_failed": "DECODE_FAILED",
                }.get(status, "QUERY_FAILED"),
                bus=bus,
                client=client,
            )
            return
        raw_b64 = str(result.get("raw_b64") or "")
        if not raw_b64:
            await self._finish_settlement_fetch(
                job_id=job_id,
                account_id=account_id,
                trading_day=trading_day,
                request_id=request_id,
                error_code="QUERY_FAILED",
                bus=bus,
                client=client,
            )
            return
        broker_trading_day = str(result.get("trading_day") or "").strip()
        target_day = trading_day or str(result.get("requested_trading_day") or "").strip() or broker_trading_day
        await self._finish_settlement_fetch(
            job_id=job_id,
            account_id=account_id,
            trading_day=target_day,
            request_id=request_id,
            error_code=None,
            bus=bus,
            client=client,
            extra={
                "broker_trading_day": broker_trading_day,
                "packets": int(result.get("packets") or 0),
                "raw_b64": raw_b64,
            },
        )

    async def _query_settlement(self, session: GatewaySession, trading_day: str) -> dict[str, Any]:
        """在会话现有 worker 上执行只读查询；不可用即失败（不建新会话）。"""
        query = getattr(getattr(session, "gateway", None), "query_settlement", None)
        if not callable(query):
            raise RuntimeError("账号会话不支持结算单查询")
        result = query(trading_day or None)
        if asyncio.iscoroutine(result):
            return cast(dict[str, Any], await result)
        return cast(dict[str, Any], result)

    async def _finish_settlement_fetch(
        self,
        *,
        job_id: str,
        account_id: int | None,
        trading_day: str,
        request_id: Any,
        error_code: str | None,
        bus: Any,
        client: Any,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        """写短 TTL 结果 key 并发布完成通知；只含分类/原文编码，不含凭证。"""
        result_key = f"{SETTLEMENT_FETCH_RESULT_KEY}:{job_id}" if job_id else ""
        result: dict[str, Any] = {
            "job_id": job_id,
            "account_id": account_id,
            "trading_day": trading_day,
            "request_id": request_id,
            "ok": error_code is None,
        }
        if error_code is None:
            result.update(dict(extra or {}))
        else:
            result["error_code"] = error_code
        if job_id:
            await client.set(
                result_key,
                json.dumps(result, ensure_ascii=False, default=str),
                ex=SETTLEMENT_FETCH_RESULT_TTL_SECONDS,
            )
        await bus.publish(
            SETTLEMENT_FETCH_DONE_CHANNEL,
            {
                "job_id": job_id,
                "account_id": account_id,
                "trading_day": trading_day,
                "request_id": request_id,
                "ok": error_code is None,
                "error_code": error_code,
                "result_key": result_key,
            },
        )
        self.logger.info(
            "结算单拉取结果 job=%s account=%s day=%s ok=%s code=%s bytes=%s",
            job_id,
            account_id,
            trading_day or "-",
            error_code is None,
            error_code or "-",
            len(str((extra or {}).get("raw_b64") or "")),
        )
