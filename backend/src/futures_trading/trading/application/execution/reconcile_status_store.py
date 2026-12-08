"""对账状态写入：Redis 键、pending 补偿与启动预检状态（fail-closed 不变）。

职责：
- 写/删 ``trade:reconcile`` Redis 状态与 ``block`` 键（TTL=120s）；
- Redis 故障进进程内 pending，恢复后由下一轮对账/预检补写；
- 维护最近一次 payload 与 ``next_retry_at`` 改写（调度变化时）。

边界：本模块负责 Redis I/O；分类/构建纯函数在 ``reconcile_status``。
不碰 CTP/DB，不改变 ``reconciled`` 门控——查询失败绝不能当成“柜台无数据”放行。
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import redis.asyncio as redis_async

from ....common.settings import settings
from .reconcile_status import (
    PREFLIGHT_RETRY_SECONDS,
    ReconcileFailureClass,
    ReconcileStatusTracker,
    build_reconcile_payload,
    classify_reconcile_error,
    classify_reconcile_outcome,
    coerce_failure_class,
    report_checked_at,
)

logger = logging.getLogger(__name__)

RECONCILE_KEY = f"{settings.redis_key_prefix}:trade:reconcile"
RECONCILE_BLOCK_KEY = f"{settings.redis_key_prefix}:trade:reconcile:block"

# P2-13：周期对账间隔与 trade_gateway 的 _reconcile_all_loop sleep 同源，
# 保证 payload 的 next_retry_at 与真实调度一致（不再是默认 2s 退避）。
RECONCILE_PERIOD_SECONDS = 60.0


def reconcile_key(account_id: int) -> str:
    """账号级对账状态键（W2-09）；旧全局键只做兼容读取。"""
    return f"{RECONCILE_KEY}:{int(account_id)}"


def reconcile_block_key(account_id: int) -> str:
    """账号级报单阻断键；A 失败不得阻断 B。"""
    return f"{RECONCILE_BLOCK_KEY}:{int(account_id)}"


# 对账元数据（last_sync_at/last_success_at/retry_count/next_retry_at）只在
# 进程内维护；Redis 里的 payload 是快照，进程重启后由首轮对账重建。
_RECONCILE_TRACKER = ReconcileStatusTracker()

# P2-13：Redis 写失败补偿。key=None 表示旧全局键；value=None 表示恢复后删除
# （启动预检恢复需要删掉全局 degraded），dict 表示重写该 payload。
_RECONCILE_PENDING: dict[int | None, dict[str, Any] | None] = {}
# 最近一次写入的 payload（调度变化时只改 next_retry_at，保留其余字段）。
_RECONCILE_LAST: dict[int | None, dict[str, Any]] = {}


def _status_key(account_id: int | None) -> int | None:
    return None if account_id is None else int(account_id)


def reset_reconcile_status_state() -> None:
    """清空进程内对账状态（测试用；生产仅进程启动时天然为空）。"""
    _RECONCILE_TRACKER.reset()
    _RECONCILE_PENDING.clear()
    _RECONCILE_LAST.clear()


async def store_reconcile_payload(
    account_id: int | None, payload: dict[str, Any] | None
) -> bool:
    """写/删对账键；返回是否成功（失败由调用方记 pending，不抛出）。

    Redis 故障不得拖垮对账循环：门控在内存 ``session.reconciled``，读取方
    读不到 ``ok=true`` 本来就会 fail-closed。
    """
    client = redis_async.from_url(settings.redis_url, decode_responses=True)
    try:
        if payload is None:
            # 删除全局 degraded/block（预检恢复），不能留下旧的阻断状态。
            await client.delete(RECONCILE_KEY, RECONCILE_BLOCK_KEY)
            return True
        if account_id is None:
            await client.set(RECONCILE_KEY, json.dumps(payload, ensure_ascii=False), ex=120)
            await client.set(RECONCILE_BLOCK_KEY, "0" if payload.get("ok") else "1", ex=120)
        else:
            stored = dict(payload)
            stored["account_id"] = int(account_id)
            await client.set(
                reconcile_key(account_id), json.dumps(stored, ensure_ascii=False), ex=120
            )
            await client.set(
                reconcile_block_key(account_id),
                "0" if payload.get("ok") else "1",
                ex=120,
            )
        return True
    except Exception as exc:  # noqa: BLE001 - Redis 故障由 pending 补偿
        logger.error(
            "对账状态写入 Redis 失败（error_class=LOCAL_REDIS，account_id=%s）：%s",
            account_id,
            exc,
        )
        return False
    finally:
        with contextlib.suppress(Exception):
            await client.aclose()


async def flush_pending_reconcile_status() -> None:
    """Redis 恢复后立即补写 pending（每轮对账/预检开头调用，不等 60s）。"""
    for account_id, payload in list(_RECONCILE_PENDING.items()):
        if await store_reconcile_payload(account_id, payload):
            _RECONCILE_PENDING.pop(account_id, None)
            logger.info(
                "对账状态 Redis 已恢复，补写 pending（account_id=%s）", account_id
            )


async def remember_reconcile_status(
    account_id: int | None, payload: dict[str, Any] | None
) -> None:
    """落 Redis 并维护 dirty：写失败记 pending，写成功顺带补写其它 pending。"""
    key = _status_key(account_id)
    if payload is not None:
        _RECONCILE_LAST[key] = payload
    if await store_reconcile_payload(account_id, payload):
        _RECONCILE_PENDING.pop(key, None)
        await flush_pending_reconcile_status()
    else:
        _RECONCILE_PENDING[key] = payload


async def rewrite_reconcile_schedule(
    account_id: int | None, *, retry_delay_seconds: float | None
) -> None:
    """调度真正变化时纠正 ``next_retry_at``（保留其余 payload 字段）。

    ``retry_delay_seconds=None`` 表示“立即重跑/无下次重试”，写 None。
    """
    key = _status_key(account_id)
    payload = _RECONCILE_LAST.get(key)
    meta = _RECONCILE_TRACKER.get(account_id)
    if payload is None or meta is None:
        return
    next_retry_at = (
        None
        if retry_delay_seconds is None
        else datetime.now(UTC) + timedelta(seconds=float(retry_delay_seconds))
    )
    meta.next_retry_at = next_retry_at.isoformat() if next_retry_at is not None else None
    await remember_reconcile_status(
        account_id, {**payload, "next_retry_at": meta.next_retry_at}
    )


async def write_reconcile_status(
    report: object | None,
    error: str | None = None,
    *,
    account_id: int | None = None,
    error_class: ReconcileFailureClass | str | None = None,
    backfill_stats: Mapping[str, int] | None = None,
    retry_delay_seconds: float = RECONCILE_PERIOD_SECONDS,
) -> None:
    """写对账状态（含失败分类与重试元数据）。

    有 account_id 时只写 ``trade:reconcile:<account_id>`` /
    ``trade:reconcile:block:<account_id>``，A 的失败不会覆盖 B 的成功；
    account_id 为空时写旧全局键（仅兼容单账号/旧调用）。

    ``retry_delay_seconds`` 必须与真实调度一致（默认周期对账 60s；启动预检
    与 resync 各自传实际退避），写入 payload 的 ``next_retry_at``。

    Redis 写入失败记 pending dirty，不向调用方抛出；Redis 恢复后由下一轮
    对账/预检的 flush 立即补写，避免旧 ``ok=true`` 残留。
    """
    now = datetime.now(UTC)
    if report is None:
        checked_at = now
        ok = False
        payload = build_reconcile_payload(
            ok=False,
            checked_at=checked_at,
            error=error or "unknown",
            error_class=(
                coerce_failure_class(error_class)
                if error_class is not None
                else classify_reconcile_error(error)
            ),
            meta=_RECONCILE_TRACKER.record(
                ok=False,
                checked_at=checked_at,
                account_id=account_id,
                retry_delay_seconds=retry_delay_seconds,
            ),
            backfill_stats=backfill_stats,
        )
    else:
        raw = report.to_dict()  # type: ignore[attr-defined]
        checked_at = report_checked_at(raw.get("checked_at"), now)
        ok = bool(raw.get("ok"))
        payload = build_reconcile_payload(
            ok=ok,
            checked_at=checked_at,
            error=None,
            error_class=(
                coerce_failure_class(error_class)
                if error_class is not None
                else classify_reconcile_outcome(ok=ok, backfill_stats=backfill_stats)
            ),
            position_diffs=raw.get("position_diffs") or (),
            order_diffs=raw.get("order_diffs") or (),
            trade_diffs=raw.get("trade_diffs") or (),
            warnings=raw.get("warnings") or (),
            meta=_RECONCILE_TRACKER.record(
                ok=ok,
                checked_at=checked_at,
                account_id=account_id,
                retry_delay_seconds=retry_delay_seconds,
            ),
            backfill_stats=backfill_stats,
        )
    await remember_reconcile_status(account_id, payload)


@dataclass(frozen=True)
class StartupPreflight:
    """启动预检结果。

    预检失败不退出进程（避免容器 restart 循环），而是保持 degraded：不建立
    CTP 会话、不放行开仓，按退避周期重试；恢复后才进入正常交易链路。
    """

    ok: bool
    checked_at: datetime
    failures: tuple[tuple[ReconcileFailureClass, str], ...] = ()


async def write_preflight_status(
    result: StartupPreflight,
    *,
    retry_delay_seconds: float | None = PREFLIGHT_RETRY_SECONDS,
) -> None:
    """把启动预检结果写到旧全局对账键（账号尚未加载，无法按账号写）。

    失败：status=degraded + block=1 + 实际重试间隔（10/20/30s）；
    成功：删除全局键/阻断键，避免假的“全局对账通过”掩盖账号级结论。
    写失败进 pending，Redis 恢复后由预检/对账下一轮 flush 立即补写。
    """
    if result.ok:
        await remember_reconcile_status(None, None)
        return
    error_class = result.failures[0][0]
    payload = build_reconcile_payload(
        ok=False,
        status="degraded",
        checked_at=result.checked_at,
        error="；".join(message for _cls, message in result.failures),
        error_class=error_class,
        meta=_RECONCILE_TRACKER.record(
            ok=False,
            checked_at=result.checked_at,
            account_id=None,
            retry_delay_seconds=retry_delay_seconds,
        ),
    )
    payload["failures"] = [
        {"error_class": str(cls), "message": message}
        for cls, message in result.failures
    ]
    await remember_reconcile_status(None, payload)


__all__ = [
    "RECONCILE_BLOCK_KEY",
    "RECONCILE_KEY",
    "RECONCILE_PERIOD_SECONDS",
    "StartupPreflight",
    "flush_pending_reconcile_status",
    "reconcile_block_key",
    "reconcile_key",
    "remember_reconcile_status",
    "reset_reconcile_status_state",
    "rewrite_reconcile_schedule",
    "store_reconcile_payload",
    "write_preflight_status",
    "write_reconcile_status",
]
