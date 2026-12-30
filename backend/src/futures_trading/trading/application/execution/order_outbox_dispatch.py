"""交易指令 outbox 投递器：扫描、抢占、发布、超时回收。

边界与不变量（docs/agents/order-outbox-design.md §6/§8/§10）：
- 与 trade_gateway 同生命周期，由 ``TradeGateway._run`` 常驻启动独立协程；
  不新增进程；
- 每轮顺序固定：过期 → 回收失联 lease → ack 超时回收 → 抢占 → 发布；
  过期行绝不投递（INV-O6）；
- 发布前校验 payload 与行字段同源（``outbox_id`` / ``idempotency_key`` /
  ``account_id``），不一致按毒 payload 转 DEAD 并写 P0 日志，绝不跨账号转发；
- publish 成功用 ``mark_published``（带 ``lease_owner``）条件写回；失败走
  退避/最大尝试/最大年龄，耗尽转 DEAD；
- 状态写失败不重试本轮：行停在 CLAIMED，lease 过期后由下一轮重发，重复
  投递由 gateway 幂等占位收敛（INV-O13）；
- 单轮异常只告警，不退出投递循环。

本模块只编排状态机与总线发布，不写 ``orders``、不做业务判定。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ....common.settings import settings
from ...infrastructure.persistence.models import OrderOutbox
from . import order_outbox as outbox

PublishOrder = Callable[[dict[str, Any]], Awaitable[None]]
NotifyExpired = Callable[[OrderOutbox], Awaitable[None]]

# 毒 payload 错误码（转 DEAD，不重试）。
PAYLOAD_MISSING = "PAYLOAD_MISSING"
PAYLOAD_OUTBOX_MISMATCH = "PAYLOAD_OUTBOX_MISMATCH"
PAYLOAD_KEY_MISMATCH = "PAYLOAD_KEY_MISMATCH"
ACCOUNT_MISMATCH = "ACCOUNT_MISMATCH"
# command_type 与 payload 不一致 / CANCEL 缺目标（§23.6）。
COMMAND_TYPE_MISMATCH = "COMMAND_TYPE_MISMATCH"
TARGET_MISMATCH = "TARGET_MISMATCH"
PUBLISH_CANCEL_MISSING = "PUBLISH_CANCEL_MISSING"


@dataclass(frozen=True)
class DispatchStats:
    """单轮投递结果（观测/测试用）。"""

    expired: int = 0
    leases_released: int = 0
    ack_timeout_dead: int = 0
    ack_timeout_requeued: int = 0
    ack_timeout_acked: int = 0
    claimed: int = 0
    published: int = 0
    publish_failed: int = 0
    dead: int = 0


def _payload_problem(row: OrderOutbox) -> str | None:
    """校验 payload 与行字段同源；返回错误码或 None（INV-O7/O14/§23.6）。

    CANCEL 行额外要求 payload.command_type == 'CANCEL' 且
    payload.target_order_id 与行一致；ORDER 行不得伪装成 CANCEL，也不得
    带 target（类型混用一律毒 payload，绝不跨类型转发）。
    """
    payload = row.payload
    if not isinstance(payload, dict) or not payload:
        return PAYLOAD_MISSING
    if str(payload.get("outbox_id") or "") != str(row.outbox_id):
        return PAYLOAD_OUTBOX_MISMATCH
    command_type = str(getattr(row, "command_type", None) or outbox.COMMAND_ORDER)
    payload_command = payload.get("command_type")
    if command_type == outbox.COMMAND_CANCEL:
        if row.target_order_id in (None, ""):
            return TARGET_MISMATCH
        if str(payload_command or "") != outbox.COMMAND_CANCEL:
            return COMMAND_TYPE_MISMATCH
        if str(payload.get("target_order_id") or "") != str(row.target_order_id):
            return TARGET_MISMATCH
    else:
        if payload_command not in (None, "", outbox.COMMAND_ORDER):
            return COMMAND_TYPE_MISMATCH
        if row.target_order_id is not None:
            return TARGET_MISMATCH
    if str(payload.get("idempotency_key") or "") != str(row.idempotency_key):
        return PAYLOAD_KEY_MISMATCH
    if row.account_id is None:
        return ACCOUNT_MISMATCH
    raw_account = payload.get("account_id")
    if raw_account in (None, ""):
        return ACCOUNT_MISMATCH
    try:
        payload_account = int(str(raw_account))
    except (TypeError, ValueError):
        return ACCOUNT_MISMATCH
    if payload_account != int(row.account_id):
        return ACCOUNT_MISMATCH
    return None


async def _mark_dead_poison(row: OrderOutbox, problem: str, logger: logging.Logger) -> bool:
    """毒 payload 转 DEAD；日志含 outbox_id/错误码但不含完整 payload。"""
    logger.error(
        "P0 outbox 毒 payload 转 DEAD outbox_id=%s account_id=%s idempotency_key=%s error_code=%s",
        row.outbox_id,
        row.account_id,
        row.idempotency_key,
        problem,
    )
    return await outbox.mark_dead(
        row.outbox_id,
        result_code=problem,
        error=f"outbox payload 校验失败: {problem}",
    )


async def dispatch_once(
    *,
    publish: PublishOrder,
    lease_owner: str,
    publish_cancel: PublishOrder | None = None,
    notify_expired: NotifyExpired | None = None,
    logger: logging.Logger | None = None,
    now: datetime | None = None,
    batch_size: int | None = None,
    lease_seconds: int | None = None,
    ack_timeout_seconds: int | None = None,
    max_attempts: int | None = None,
    max_age_seconds: int | None = None,
    cancel_max_age_seconds: int | None = None,
) -> DispatchStats:
    """执行一轮投递（可单测；无外部循环/无 sleep）。

    ``publish`` 只投递 ``command_type=ORDER``；``publish_cancel``
    投递 CANCEL（装配时传 ``bus.publish_order_cancel``）。CANCEL 行缺少
    回调按毒 payload 转 DEAD（配置错误必须响亮且不跨类型转发）。
    """
    log = logger or logging.getLogger(__name__)
    current = now or datetime.now(UTC)

    expired_rows = await outbox.expire_due_rows(now=current)
    expired = len(expired_rows)
    if notify_expired is not None:
        for expired_row in expired_rows:
            # 过期回执属于通知链，失败不得阻断本轮抢占/发布。
            with contextlib.suppress(Exception):
                await notify_expired(expired_row)
    leases_released = await outbox.release_expired_leases(now=current)
    ack_dead, ack_requeued, ack_acked = await outbox.requeue_ack_timeouts(
        ack_timeout_seconds=ack_timeout_seconds,
        max_attempts=max_attempts,
        max_age_seconds=max_age_seconds,
        cancel_max_age_seconds=cancel_max_age_seconds,
        now=current,
    )
    rows = await outbox.claim(
        lease_owner=lease_owner,
        batch_size=batch_size,
        lease_seconds=lease_seconds,
        now=current,
    )

    published = 0
    publish_failed = 0
    dead = 0
    for row in rows:
        problem = _payload_problem(row)
        if problem is not None:
            if await _mark_dead_poison(row, problem, log):
                dead += 1
            continue
        is_cancel = str(getattr(row, "command_type", None) or outbox.COMMAND_ORDER) == outbox.COMMAND_CANCEL
        publisher = publish_cancel if is_cancel else publish
        if publisher is None:
            if await _mark_dead_poison(row, PUBLISH_CANCEL_MISSING, log):
                dead += 1
            continue
        try:
            await publisher(dict(row.payload))
        except Exception as exc:  # noqa: BLE001 - publish 失败必须退避重试，不退出循环
            publish_failed += 1
            error = f"{type(exc).__name__}: {exc}"[:500]
            written = await outbox.mark_publish_failed(
                row.outbox_id,
                error=error,
                lease_owner=lease_owner,
                max_attempts=max_attempts,
                max_age_seconds=max_age_seconds,
                cancel_max_age_seconds=cancel_max_age_seconds,
                now=current,
            )
            log.warning(
                "outbox 发布失败 outbox_id=%s account_id=%s attempt=%s error=%s 写回=%s",
                row.outbox_id,
                row.account_id,
                row.attempt_count,
                type(exc).__name__,
                written,
            )
            continue
        written = await outbox.mark_published(row.outbox_id, lease_owner=lease_owner, now=current)
        if written:
            published += 1
        else:
            # 行已不是本 lease 的 CLAIMED（被终态覆盖/lease 丢失）：不重试本轮，
            # 由 gateway 幂等与下一轮状态收敛。
            log.info(
                "outbox 发布成功但发布态未写回（行已推进）outbox_id=%s 当前状态未知",
                row.outbox_id,
            )

    if expired or leases_released or ack_dead or ack_requeued or ack_acked or rows:
        log.info(
            "outbox 投递轮次 expired=%s lease_released=%s ack_dead=%s"
            " ack_requeued=%s ack_acked=%s claimed=%s published=%s failed=%s dead=%s",
            expired,
            leases_released,
            ack_dead,
            ack_requeued,
            ack_acked,
            len(rows),
            published,
            publish_failed,
            dead,
        )
    return DispatchStats(
        expired=expired,
        leases_released=leases_released,
        ack_timeout_dead=ack_dead,
        ack_timeout_requeued=ack_requeued,
        ack_timeout_acked=ack_acked,
        claimed=len(rows),
        published=published,
        publish_failed=publish_failed,
        dead=dead,
    )


async def outbox_dispatch_loop(
    *,
    publish: PublishOrder,
    stop: asyncio.Event,
    lease_owner: str,
    publish_cancel: PublishOrder | None = None,
    notify_expired: NotifyExpired | None = None,
    logger: logging.Logger | None = None,
    poll_seconds: float | None = None,
) -> None:
    """常驻投递循环；``stop`` 置位后退出。单轮异常只告警。"""
    log = logger or logging.getLogger(__name__)
    interval = max(0.05, float(poll_seconds if poll_seconds is not None else settings.outbox_poll_seconds))
    log.info("outbox 投递器启动 lease_owner=%s poll=%.2fs", lease_owner, interval)
    while not stop.is_set():
        try:
            await dispatch_once(
                publish=publish,
                publish_cancel=publish_cancel,
                notify_expired=notify_expired,
                lease_owner=lease_owner,
                logger=log,
            )
        except Exception as exc:  # noqa: BLE001 - 单轮异常（DB/Redis）不得退出投递循环
            log.error("outbox 投递轮次异常（下一轮重试）: %s", exc)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            continue
    log.info("outbox 投递器退出 lease_owner=%s", lease_owner)


__all__ = [
    "ACCOUNT_MISMATCH",
    "COMMAND_TYPE_MISMATCH",
    "DispatchStats",
    "NotifyExpired",
    "PAYLOAD_KEY_MISMATCH",
    "PAYLOAD_MISSING",
    "PAYLOAD_OUTBOX_MISMATCH",
    "PUBLISH_CANCEL_MISSING",
    "TARGET_MISMATCH",
    "dispatch_once",
    "outbox_dispatch_loop",
]
