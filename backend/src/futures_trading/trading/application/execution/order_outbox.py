"""交易指令 DB outbox 应用服务（O1-A 骨架）。

边界与不变量（docs/agents/order-outbox-design.md §4/§5/§6）：
- 只负责 outbox 行状态机与事务内抢占；不发布 Redis、不执行订单、不写 orders；
- ``enqueue`` 供 producer 在业务事务内调用（可传外部 ``session``）；
- ``claim`` 在事务内用 ``FOR UPDATE SKIP LOCKED`` + lease，事务提交后才由调用方 publish；
- 所有迁移都是条件 UPDATE（带当前状态/lease），终态不被重复覆盖；
- 过期优先于投递，过期行只进 ``EXPIRED``，重试耗尽进 ``DEAD``，均不自动复活；
- 非终态行永不删除；``purge_terminal`` 只清理超过保留期的终态行；
- 时间一律带时区（DB timestamptz / ``models.utc_now`` 口径），不做 +8 转换。

本模块是手动 OPEN、策略单、撤单、amend 的唯一交易指令投递入口；O4-D 硬切后
不存在分层开关或旧 direct publish 回退。F-10/roll/保护单为明确例外。
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ....common.settings import settings
from ...infrastructure.persistence.database import database
from ...infrastructure.persistence.models import (
    ORDER_OUTBOX_SOURCES,
    AuditLog,
    Order,
    OrderOutbox,
    StrategyOrderIntent,
)
from .order_projection import RESERVATION_REASON

logger = logging.getLogger(__name__)

STATUS_PENDING = "PENDING"
STATUS_CLAIMED = "CLAIMED"
STATUS_PUBLISHED = "PUBLISHED"
STATUS_ACKED = "ACKED"
STATUS_REJECTED = "REJECTED"
STATUS_EXPIRED = "EXPIRED"
STATUS_CANCELLED = "CANCELLED"
STATUS_DEAD = "DEAD"

# 指令种类（O4-A）：ORDER=下单（O1/O2），CANCEL=撤单。
COMMAND_ORDER = "ORDER"
COMMAND_CANCEL = "CANCEL"

# 订单已终态：不再建撤单 outbox 行（API 保持 409；gateway 预检 ACKED）。
TERMINAL_ORDER_STATUSES = frozenset({"FILLED", "CANCELLED", "REJECTED"})

# orders 已交柜台/终态：dispatcher 看到这些状态应把 outbox 收敛为 ACKED，
# 不得按 ack 超时重发（与 trade_gateway._SUBMITTED_ORDER_STATUSES 同口径）。
SUBMITTED_ORDER_STATUSES = frozenset(
    {"SUBMITTED", "PARTIAL", "FILLED", "CANCELLED", "REJECTED"}
)

# 非终态：永不删除，可继续被 dispatcher 处理。
ACTIVE_STATUSES = (STATUS_PENDING, STATUS_CLAIMED, STATUS_PUBLISHED)
TERMINAL_STATUSES = (
    STATUS_ACKED,
    STATUS_REJECTED,
    STATUS_EXPIRED,
    STATUS_CANCELLED,
    STATUS_DEAD,
)

# 设计 §6.3：退避上限与基数；jitter 由调用方注入，测试默认 0。
BACKOFF_BASE_SECONDS = 1.0
BACKOFF_MAX_SECONDS = 30.0

# O2-B：策略单 producer 侧取消口径（INV-O2-6/8）。
STRATEGY_SOURCE = "STRATEGY"
# 只有未投递行（PENDING/CLAIMED）可由 producer 取消；PUBLISHED 可能已在
# gateway 队列中，必须由 gateway intent 门控/expiry 收敛（§22.6）。
CANCELLABLE_STATUSES = (STATUS_PENDING, STATUS_CLAIMED)
CANCELLED_INSTANCE_STOPPED = "INSTANCE_STOPPED"
CANCELLED_ACCOUNT_INACTIVE = "ACCOUNT_INACTIVE"
CANCELLED_RESTART_DROPPED = "RESTART_DROPPED"
CANCELLED_INTENT_NOT_ACTIVE = "INTENT_NOT_ACTIVE"
# intent 已是这些终态时，其未投递 outbox 行不得再执行（producer 兜底）。
TERMINAL_INTENT_STATUSES = ("CANCELLED", "REJECTED", "SUPERSEDED")
AUDIT_OUTBOX_CANCELLED = "order_outbox.cancelled"


# O4-B：`client_request_id` 参数指纹覆盖所有会影响下单结果的字段（§24.3）。
# 只做“同一请求”判等，不作为业务键；不得漏掉任一可改变报单内容的字段。
REQUEST_FINGERPRINT_FIELDS: tuple[str, ...] = (
    "account_id",
    "contract",
    "direction",
    "offset",
    "quantity",
    "price_type",
    "limit_price",
    "stop_loss_price",
    "take_profit_price",
    "trailing_mode",
    "trail_distance",
)

# 这些字段是数值（价格/数量/距离），指纹与 payload 冲突比较都必须先做
# Decimal 归一化：``"3500"``/``"3500.0"``/``Decimal("3500.00")`` 是同一个值，
# 直接 ``str()`` 会把同一请求误判成参数冲突（O4-P1）。
_DECIMAL_IDENTITY_FIELDS = frozenset(
    {
        "quantity",
        "limit_price",
        "stop_loss_price",
        "take_profit_price",
        "trail_distance",
    }
)


def normalize_decimal(value: Any) -> str:
    """数值归一（去尾零，``format 'f'`` 避开科学计数法；非法值退回 str）。

    指纹/冲突判等与观测展示共用这一处 Decimal 归一，禁止各模块再各写一份；
    ``"3500"``/``"3500.0"``/``Decimal("3500.00")`` 必须得到同一字符串。
    """
    try:
        parsed = Decimal(str(value))
    except (ArithmeticError, TypeError, ValueError):
        return str(value)
    if parsed.is_finite():
        return format(parsed.normalize(), "f")
    return str(value)


def _normalize_identity_value(field: str, value: Any) -> str:
    """指纹/冲突判等的单值归一化（数值字段走 ``normalize_decimal``）。"""
    if field in _DECIMAL_IDENTITY_FIELDS:
        return normalize_decimal(value)
    return str(value)


def order_id_for(instance_id: str, idempotency_key: str) -> str:
    """与 ``order_projection.command_reservation_record`` 同一公式（§4.4）。"""
    return f"{instance_id}-{idempotency_key}"


def normalize_request_payload(payload: Mapping[str, Any]) -> dict[str, str | None]:
    """抽取指纹字段并统一为字符串（None 保持 None）。

    输入是 ``command_to_payload`` 结构或 outbox 行 payload 信封；两者字段类型
    一致（价格/数量已是字符串），这里再做一次防御性归一化，避免 int/str
    混用导致同一请求被误判为参数冲突。数值字段按 Decimal 归一化，使
    ``"3500"`` 与 ``"3500.0"`` 指纹一致（O4-P1）。
    """
    return {
        field: (
            None
            if payload.get(field) is None
            else _normalize_identity_value(field, payload.get(field))
        )
        for field in REQUEST_FINGERPRINT_FIELDS
    }


def request_fingerprint(payload: Mapping[str, Any]) -> str:
    """规范化参数指纹：sha256(JSON(sort_keys))（§24.3）。"""
    normalized = normalize_request_payload(payload)
    blob = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode()).hexdigest()


def fingerprint_diff_fields(
    left: Mapping[str, Any], right: Mapping[str, Any]
) -> list[str]:
    """返回两个 payload 指纹字段的差异字段名（诊断/409 文案用，不含取值）。"""
    left_normalized = normalize_request_payload(left)
    right_normalized = normalize_request_payload(right)
    return [
        field
        for field in REQUEST_FINGERPRINT_FIELDS
        if left_normalized[field] != right_normalized[field]
    ]


async def get_by_client_request_id(
    session: AsyncSession, client_request_id: str
) -> OrderOutbox | None:
    """读取客户端请求幂等键对应的 outbox 行（同一事务内可见，§24.4）。"""
    if not client_request_id:
        return None
    return (
        await session.execute(
            select(OrderOutbox).where(
                OrderOutbox.client_request_id == client_request_id
            )
        )
    ).scalar_one_or_none()


def backoff_delay(attempt: int, *, jitter: float = 0.0) -> float:
    """``min(30s, 1s * 2^(attempt-1)) + jitter``（消耗一次尝试后的等待）。"""
    exponent = max(0, int(attempt) - 1)
    delay = min(BACKOFF_MAX_SECONDS, BACKOFF_BASE_SECONDS * float(2**exponent))
    return float(delay) + max(0.0, float(jitter))


def _require_aware(value: datetime, field: str) -> datetime:
    """拒绝 naive datetime：所有比较必须在同一时区口径（INV-O15）。"""
    if value.tzinfo is None:
        raise ValueError(f"outbox {field} 必须是带时区的 datetime")
    return value


def _now(now: datetime | None) -> datetime:
    value = now or datetime.now(UTC)
    return _require_aware(value, "now")


def _payload_envelope(
    payload: dict[str, Any],
    *,
    outbox_id: str,
    batch_id: str | None,
    leg_no: int,
    leg_count: int,
    source: str,
    expires_at: datetime,
    instance_id: str,
    contract: str,
    symbol: str,
    direction: str,
    offset: str,
    quantity: Decimal,
    signal_id: str | None,
    idempotency_key: str,
    account_id: int,
) -> dict[str, Any]:
    """补 outbox 元字段；身份/账号/业务字段冲突时 fail-closed（INV-O7）。

    payload 中已带的行字段不得与本次 enqueue 的行参数不一致：信封会覆盖这些
    字段，若静默覆盖就会把 producer 的 bug（例如行与 payload 不同源）藏起来，
    gateway 投递的可能是另一套业务语义。冲突一律 raise，由 producer 事务回滚。
    """
    for field, expected in (
        ("outbox_id", outbox_id),
        ("idempotency_key", idempotency_key),
        ("instance_id", instance_id),
        ("contract", contract),
        ("symbol", symbol),
        ("direction", direction),
        ("offset", offset),
        ("quantity", quantity),
        ("signal_id", signal_id),
        ("source", source),
    ):
        current = payload.get(field)
        if current is None:
            continue
        if _normalize_identity_value(field, current) != _normalize_identity_value(
            field, expected
        ):
            raise ValueError(f"outbox payload.{field} 与行不一致")
    current_account = payload.get("account_id")
    if current_account is not None and str(current_account) != str(account_id):
        raise ValueError("outbox payload.account_id 与行不一致")

    envelope = dict(payload)
    envelope.update(
        {
            "outbox_id": outbox_id,
            "batch_id": batch_id,
            "leg_no": leg_no,
            "leg_count": leg_count,
            "source": source,
            "expires_at": expires_at.isoformat(),
            "instance_id": instance_id,
            "contract": contract,
            "symbol": symbol,
            "direction": direction,
            "offset": offset,
            "quantity": str(quantity),
            "signal_id": signal_id,
            "idempotency_key": idempotency_key,
            "account_id": account_id,
        }
    )
    return envelope


async def enqueue(
    *,
    outbox_id: str,
    source: str,
    account_id: int | None,
    instance_id: str,
    idempotency_key: str,
    contract: str,
    symbol: str,
    direction: str,
    offset: str,
    quantity: Decimal,
    payload: dict[str, Any],
    expires_at: datetime,
    signal_id: str | None = None,
    batch_id: str | None = None,
    leg_no: int = 0,
    leg_count: int = 1,
    payload_version: int = 1,
    client_request_id: str | None = None,
    now: datetime | None = None,
    session: AsyncSession | None = None,
) -> OrderOutbox:
    """写入 PENDING 行；唯一键冲突时返回既有行且不覆盖其状态。

    幂等边界（O4-B）：
    - ``idempotency_key`` 冲突 → 返回既有行（O1 语义不变）；
    - ``client_request_id``（可选，非空时全局唯一）冲突 → 返回既有行，
      由 producer 负责比较参数指纹；收到既有行时**不得**把它当作本次新建。
    两列都不允许覆盖既有终态/``expires_at``（INV-O4B-1）。

    producer 必须把本调用放进业务事务（传 ``session``）；不传时自开事务，
    仅用于独立的排障/测试路径。账号必须非空（设计 §4.1）；账号删除后的
    NULL 行由 maintenance/人工处理，不由 enqueue 产生。
    """
    _require_aware(expires_at, "expires_at")
    if source not in ORDER_OUTBOX_SOURCES:
        raise ValueError(f"未知 outbox source: {source}")
    if account_id is None or int(account_id) <= 0:
        raise ValueError("outbox account_id 必须为正整数")
    if quantity <= 0:
        raise ValueError("outbox quantity 必须为正")
    if leg_no < 0 or leg_count < 1 or leg_no >= leg_count:
        raise ValueError("outbox leg_no/leg_count 非法")
    if client_request_id is not None and not 1 <= len(client_request_id) <= 64:
        raise ValueError("outbox client_request_id 长度必须为 1..64")

    created_at = _now(now)
    envelope = _payload_envelope(
        payload,
        outbox_id=outbox_id,
        batch_id=batch_id,
        leg_no=leg_no,
        leg_count=leg_count,
        source=source,
        expires_at=expires_at,
        instance_id=instance_id,
        contract=contract,
        symbol=symbol,
        direction=direction,
        offset=offset,
        quantity=quantity,
        signal_id=signal_id,
        idempotency_key=idempotency_key,
        account_id=int(account_id),
    )
    values: dict[str, Any] = {
        "outbox_id": outbox_id,
        "batch_id": batch_id,
        "leg_no": leg_no,
        "leg_count": leg_count,
        "source": source,
        "account_id": int(account_id),
        "instance_id": instance_id,
        "signal_id": signal_id,
        "idempotency_key": idempotency_key,
        "order_id": order_id_for(instance_id, idempotency_key),
        "contract": contract,
        "symbol": symbol,
        "direction": direction,
        "offset": offset,
        "quantity": quantity,
        "payload": envelope,
        "payload_version": payload_version,
        "expires_at": expires_at,
        "next_attempt_at": created_at,
        "created_at": created_at,
        "updated_at": created_at,
        "client_request_id": client_request_id,
    }

    async def _insert(target: AsyncSession) -> OrderOutbox:
        # 不指定冲突目标：同时覆盖 idempotency_key 与部分唯一索引
        # uq_order_outbox_client_request（O4-B）。冲突后按两个键回查既有行；
        # 两者都没有命中说明是 outbox_id 等非幂等键冲突，属编程错误。
        statement = (
            pg_insert(OrderOutbox)
            .values(**values)
            .on_conflict_do_nothing()
            .returning(OrderOutbox.id)
        )
        row_id = (await target.execute(statement)).scalar_one_or_none()
        if row_id is not None:
            inserted = await target.get(OrderOutbox, int(row_id))
            if inserted is None:  # pragma: no cover - returning 后同事务必可见
                raise RuntimeError("outbox 插入后无法读取行")
            return inserted
        existing = (
            await target.execute(
                select(OrderOutbox).where(OrderOutbox.idempotency_key == idempotency_key)
            )
        ).scalar_one_or_none()
        if existing is None and client_request_id is not None:
            existing = await get_by_client_request_id(target, client_request_id)
        if existing is None:  # pragma: no cover - 冲突必有行
            raise RuntimeError("outbox 幂等键冲突但未找到既有行")
        logger.info(
            "outbox 幂等键已存在，返回既有行 outbox_id=%s status=%s client_request_id=%s",
            existing.outbox_id,
            existing.status,
            existing.client_request_id,
        )
        return existing

    if session is not None:
        return await _insert(session)
    async with database.session() as own_session:
        return await _insert(own_session)


class CancelTargetUnavailableError(RuntimeError):
    """CANCEL outbox 目标不可撤：不存在/账号不符/已终态/无可撤数量。"""


def _cancel_keys(target_order_id: str) -> tuple[str, str]:
    """撤单指令键与观测 order_id（§23.2.2：sha256 截断，一次一值）。"""
    idempotency_key = "cancel:" + hashlib.sha256(
        f"{target_order_id}|{uuid.uuid4().hex}".encode()
    ).hexdigest()[:32]
    order_id = "cancel-" + hashlib.sha256(target_order_id.encode()).hexdigest()[:24]
    return idempotency_key, order_id


async def get_active_cancel(
    session: AsyncSession, *, target_order_id: str
) -> OrderOutbox | None:
    """读取目标订单在途撤单行（同一事务内可见）。"""
    return (
        await session.execute(
            select(OrderOutbox).where(
                OrderOutbox.command_type == COMMAND_CANCEL,
                OrderOutbox.target_order_id == target_order_id,
                OrderOutbox.status.in_(ACTIVE_STATUSES),
            )
        )
    ).scalar_one_or_none()


async def enqueue_cancel(
    session: AsyncSession,
    *,
    outbox_id: str,
    target_order_id: str,
    account_id: int,
    actor: str,
    reason: str | None = None,
    now: datetime | None = None,
    expires_at: datetime | None = None,
) -> tuple[OrderOutbox, bool]:
    """在业务事务内写 CANCEL outbox 行；返回 ``(row, created)``。

    字段口径（设计 §23.2.2）：业务列从目标订单复制，
    ``quantity = orders.quantity - filled_quantity`` 必须 > 0；账号非空且与
    目标订单一致；在途唯一索引保证同一订单最多一个有效撤单指令，重复调用
    返回既有行（``created=False``），不覆盖其状态。

    fail-closed：目标不存在/账号不符/已终态/无可撤数量抛
    ``CancelTargetUnavailableError``，由调用方映射为 409/跳过；不生成行。

    本函数只写 outbox，不写 audit、不发布总线；调用方必须把 audit 放进同一
    ``session``（INV-O4A-1），提交后由 dispatcher 投递。
    """
    current = _now(now)
    if not str(target_order_id).strip():
        raise ValueError("撤单 outbox 缺少 target_order_id")
    target_account = int(account_id)
    if target_account <= 0:
        raise ValueError("撤单 outbox account_id 必须为正整数")
    effective_expires = expires_at or (
        current + timedelta(seconds=max(1, int(settings.outbox_cancel_ttl_seconds)))
    )
    _require_aware(effective_expires, "expires_at")

    existing = await get_active_cancel(session, target_order_id=target_order_id)
    if existing is not None:
        logger.info(
            "撤单 outbox 在途行已存在，返回既有行 target_order_id=%s outbox_id=%s",
            target_order_id,
            existing.outbox_id,
        )
        return existing, False

    order = (
        await session.execute(select(Order).where(Order.order_id == target_order_id))
    ).scalar_one_or_none()
    if order is None:
        raise CancelTargetUnavailableError(f"订单 {target_order_id} 不存在")
    if order.account_id is None or int(order.account_id) != target_account:
        raise CancelTargetUnavailableError("订单账号与撤单请求账号不一致")
    status = str(order.status).upper()
    if status in TERMINAL_ORDER_STATUSES:
        raise CancelTargetUnavailableError(f"订单已终态 {status}，无法撤单")
    remaining = Decimal(order.quantity) - Decimal(order.filled_quantity)
    if remaining <= 0:
        raise CancelTargetUnavailableError("订单无可撤数量（已全部成交）")

    instance_id = str(order.instance_id)
    # source 沿用目标订单域（Q12）：manual → MANUAL，其余 → STRATEGY。
    source = "MANUAL" if instance_id == "manual" else STRATEGY_SOURCE
    idempotency_key, cancel_order_id = _cancel_keys(target_order_id)
    requested_at = current.isoformat()
    payload: dict[str, Any] = {
        "outbox_id": outbox_id,
        "command_type": COMMAND_CANCEL,
        "target_order_id": target_order_id,
        "idempotency_key": idempotency_key,
        "account_id": target_account,
        "instance_id": instance_id,
        "actor": actor,
        "reason": reason,
        "requested_at": requested_at,
        "expires_at": effective_expires.isoformat(),
    }
    values: dict[str, Any] = {
        "outbox_id": outbox_id,
        "command_type": COMMAND_CANCEL,
        "target_order_id": target_order_id,
        "batch_id": None,
        "leg_no": 0,
        "leg_count": 1,
        "source": source,
        "account_id": target_account,
        "instance_id": instance_id,
        "signal_id": None,
        "idempotency_key": idempotency_key,
        "order_id": cancel_order_id,
        "contract": order.contract,
        "symbol": order.symbol,
        "direction": order.direction,
        "offset": order.offset,
        "quantity": remaining,
        "payload": payload,
        "payload_version": 1,
        "expires_at": effective_expires,
        "next_attempt_at": current,
        "created_at": current,
        "updated_at": current,
    }
    statement = (
        pg_insert(OrderOutbox)
        .values(**values)
        # 部分唯一索引只覆盖在途 CANCEL；冲突即“同一订单已有在途撤单”。
        .on_conflict_do_nothing(
            index_elements=[OrderOutbox.target_order_id],
            index_where=text(
                "command_type = 'CANCEL' AND status IN "
                "('PENDING','CLAIMED','PUBLISHED')"
            ),
        )
        .returning(OrderOutbox.id)
    )
    row_id = (await session.execute(statement)).scalar_one_or_none()
    if row_id is None:
        concurrent = await get_active_cancel(session, target_order_id=target_order_id)
        if concurrent is None:  # pragma: no cover - 冲突必有在途行
            raise RuntimeError("撤单 outbox 在途唯一冲突但未找到既有行")
        logger.info(
            "撤单 outbox 并发在途冲突，返回既有行 target_order_id=%s outbox_id=%s",
            target_order_id,
            concurrent.outbox_id,
        )
        return concurrent, False
    inserted = await session.get(OrderOutbox, int(row_id))
    if inserted is None:  # pragma: no cover - returning 后同事务必可见
        raise RuntimeError("撤单 outbox 插入后无法读取行")
    logger.info(
        "撤单 outbox 已入队 target_order_id=%s outbox_id=%s account_id=%s",
        target_order_id,
        outbox_id,
        target_account,
    )
    return inserted, True


async def get(outbox_id: str) -> OrderOutbox | None:
    """按对外命令 ID 读取行（观测/测试用，只读）。"""
    async with database.session() as session:
        return (
            await session.execute(
                select(OrderOutbox).where(OrderOutbox.outbox_id == outbox_id)
            )
        ).scalar_one_or_none()


async def expire_due(*, now: datetime | None = None) -> int:
    """把到期的非终态行置 EXPIRED（过期优先于投递）。"""
    current = _now(now)
    async with database.session() as session:
        return await _expire_due(session, current)


async def _expire_due(session: AsyncSession, now: datetime) -> int:
    result = await session.execute(
        update(OrderOutbox)
        .where(
            OrderOutbox.status.in_(ACTIVE_STATUSES),
            OrderOutbox.expires_at <= now,
        )
        .values(
            status=STATUS_EXPIRED,
            terminal_at=now,
            result_code="ORDER_EXPIRED",
            lease_owner=None,
            lease_expires_at=None,
            updated_at=now,
        )
    )
    count = int(getattr(result, "rowcount", 0) or 0)
    if count:
        logger.info("outbox 过期行标记 EXPIRED count=%s", count)
    return count


async def release_expired_leases(*, now: datetime | None = None) -> int:
    """把 lease 已过期的 CLAIMED 行退回 PENDING（进程崩溃可重抢）。

    过期优先由 ``claim`` 先执行 ``_expire_due``；本函数只处理“指令仍有效、
    只是投递者失联”的行，不增加 attempt_count（attempt 在 claim 时已计）。
    """
    current = _now(now)
    async with database.session() as session:
        return await _release_expired_leases(session, current)


async def _release_expired_leases(session: AsyncSession, now: datetime) -> int:
    result = await session.execute(
        update(OrderOutbox)
        .where(
            OrderOutbox.status == STATUS_CLAIMED,
            OrderOutbox.lease_expires_at.is_not(None),
            OrderOutbox.lease_expires_at < now,
        )
        .values(
            status=STATUS_PENDING,
            lease_owner=None,
            lease_expires_at=None,
            updated_at=now,
        )
    )
    count = int(getattr(result, "rowcount", 0) or 0)
    if count:
        logger.info("outbox 过期 lease 退回 PENDING count=%s", count)
    return count


async def requeue_ack_timeouts(
    *,
    ack_timeout_seconds: int | None = None,
    max_attempts: int | None = None,
    max_age_seconds: int | None = None,
    cancel_max_age_seconds: int | None = None,
    now: datetime | None = None,
) -> tuple[int, int, int]:
    """``PUBLISHED`` 超时未 ack：先查 orders 再决定收敛/重发（§6.3/§7.2）。

    返回 ``(dead_count, requeued_count, acked_count)``。调用方必须在本轮
    ``expire_due`` 之后执行：``expires_at <= now`` 的行已被置 EXPIRED，这里
    再排除，保证过期指令绝不因 ack 超时而被重新投递（INV-O6）。

    ORDER 行回退前用 ``orders.idempotency_key`` 校验出口是否已接管（S2）：

    - 订单已下发（有 OrderRef）或已是终态 → 收敛 ``ACKED``
      (``DUPLICATE_SUPPRESSED``)，不重发、不判 DEAD；
    - 订单仍是占位行（无 OrderRef + ``RESERVATION_REASON``）且未超过最大
      年龄 → 跳过本轮：gateway 可能仍在执行（MARKET 追单约 20s），不能
      仅凭时间重发，更不能把执行中的占位行判成孤儿；
    - 占位超过最大年龄 / 无订单行 → 走原 DEAD/退避重发规则。

    CANCEL 行（O4-A/INV-O4A-6）**不进入 orders 幂等收敛**：撤单键与
    ``orders.idempotency_key`` 无对应关系；ack 超时直接按退避重发，DEAD 年龄
    用 ``OUTBOX_CANCEL_MAX_AGE_SECONDS``（默认 1800s），不能被 ORDER 的
    300s 提前判死（§23.6）。

    ``last_published_at`` 为空的 PUBLISHED 行无法计算超时，保持原状并由
    dispatcher 日志告警（O1-A 一般项，本批不改语义）。
    """
    current = _now(now)
    timeout = (
        ack_timeout_seconds
        if ack_timeout_seconds is not None
        else settings.outbox_ack_timeout_seconds
    )
    attempt_limit = max_attempts if max_attempts is not None else settings.outbox_max_attempts
    age_limit = (
        max_age_seconds if max_age_seconds is not None else settings.outbox_max_age_seconds
    )
    cancel_age_limit = (
        cancel_max_age_seconds
        if cancel_max_age_seconds is not None
        else settings.outbox_cancel_max_age_seconds
    )
    cutoff = current - timedelta(seconds=max(0, int(timeout)))
    age_cutoff = current - timedelta(seconds=max(0, int(age_limit)))
    cancel_age_cutoff = current - timedelta(seconds=max(0, int(cancel_age_limit)))
    async with database.session() as session:
        timeout_rows = (
            await session.execute(
                select(
                    OrderOutbox.id,
                    OrderOutbox.idempotency_key,
                    OrderOutbox.created_at,
                    OrderOutbox.command_type,
                ).where(
                    OrderOutbox.status == STATUS_PUBLISHED,
                    OrderOutbox.last_published_at.is_not(None),
                    OrderOutbox.last_published_at < cutoff,
                )
            )
        ).all()

        acked_count = 0
        converged_ids: list[int] = []
        skipped_ids: set[int] = set()
        # 只有 ORDER 行有对应 orders 行；CANCEL 行绝不按 idempotency_key 查订单。
        order_rows = [
            row
            for row in timeout_rows
            if str(row.command_type or COMMAND_ORDER) == COMMAND_ORDER
        ]
        if order_rows:
            keys = {str(row.idempotency_key) for row in order_rows}
            orders = (
                await session.execute(
                    select(
                        Order.idempotency_key,
                        Order.status,
                        Order.order_ref,
                        Order.reject_reason,
                    ).where(Order.idempotency_key.in_(keys))
                )
            ).all()
            by_key = {str(order.idempotency_key): order for order in orders}
            for row in order_rows:
                order = by_key.get(str(row.idempotency_key))
                if order is None:
                    continue
                if (
                    order.order_ref not in (None, "")
                    or str(order.status).upper() in SUBMITTED_ORDER_STATUSES
                ):
                    converged_ids.append(row.id)
                    continue
                if (
                    str(order.status).upper() == "PENDING"
                    and order.reject_reason == RESERVATION_REASON
                    and row.created_at > age_cutoff
                ):
                    skipped_ids.add(row.id)
            if converged_ids:
                converged_result = await session.execute(
                    update(OrderOutbox)
                    .where(
                        OrderOutbox.id.in_(converged_ids),
                        OrderOutbox.status == STATUS_PUBLISHED,
                    )
                    .values(
                        status=STATUS_ACKED,
                        last_ack_at=current,
                        terminal_at=current,
                        result_code="DUPLICATE_SUPPRESSED",
                        lease_owner=None,
                        lease_expires_at=None,
                        updated_at=current,
                    )
                )
                acked_count = int(getattr(converged_result, "rowcount", 0) or 0)
                if acked_count:
                    logger.info(
                        "outbox PUBLISHED 超时但订单已下发，收敛 ACKED count=%s",
                        acked_count,
                    )

        converged_id_set = set(converged_ids)
        remaining_order_ids = [
            row.id
            for row in order_rows
            if row.id not in skipped_ids and row.id not in converged_id_set
        ]
        remaining_cancel_ids = [
            row.id
            for row in timeout_rows
            if str(row.command_type or "") == COMMAND_CANCEL
        ]
        if not remaining_order_ids and not remaining_cancel_ids:
            return 0, 0, acked_count

        async def _apply(ids: list[int], age_deadline: datetime) -> tuple[int, int]:
            """先判耗尽（DEAD），再回退未耗尽的行；重复执行幂等。"""
            if not ids:
                return 0, 0
            dead_result = await session.execute(
                update(OrderOutbox)
                .where(
                    OrderOutbox.id.in_(ids),
                    OrderOutbox.status == STATUS_PUBLISHED,
                    OrderOutbox.last_published_at.is_not(None),
                    OrderOutbox.last_published_at < cutoff,
                    or_(
                        OrderOutbox.attempt_count >= attempt_limit,
                        OrderOutbox.created_at <= age_deadline,
                    ),
                )
                .values(
                    status=STATUS_DEAD,
                    terminal_at=current,
                    result_code="MAX_ATTEMPTS",
                    lease_owner=None,
                    lease_expires_at=None,
                    updated_at=current,
                )
            )
            requeue_result = await session.execute(
                update(OrderOutbox)
                .where(
                    OrderOutbox.id.in_(ids),
                    OrderOutbox.status == STATUS_PUBLISHED,
                    OrderOutbox.last_published_at.is_not(None),
                    OrderOutbox.last_published_at < cutoff,
                    OrderOutbox.expires_at > current,
                    OrderOutbox.attempt_count < attempt_limit,
                    OrderOutbox.created_at > age_deadline,
                )
                .values(
                    status=STATUS_PENDING,
                    next_attempt_at=current,
                    attempt_count=OrderOutbox.attempt_count + 1,
                    result_code=func.coalesce(OrderOutbox.result_code, "ACK_TIMEOUT"),
                    lease_owner=None,
                    lease_expires_at=None,
                    updated_at=current,
                )
            )
            return (
                int(getattr(dead_result, "rowcount", 0) or 0),
                int(getattr(requeue_result, "rowcount", 0) or 0),
            )

        order_dead, order_requeued = await _apply(
            remaining_order_ids, age_cutoff
        )
        cancel_dead, cancel_requeued = await _apply(
            remaining_cancel_ids, cancel_age_cutoff
        )
        dead_count = order_dead + cancel_dead
        requeue_count = order_requeued + cancel_requeued
        if dead_count:
            logger.error("outbox PUBLISHED 超时耗尽转 DEAD count=%s（P0）", dead_count)
        if requeue_count:
            logger.info("outbox PUBLISHED 超时退回 PENDING count=%s", requeue_count)
        return dead_count, requeue_count, acked_count


async def claim(
    *,
    lease_owner: str,
    batch_size: int | None = None,
    lease_seconds: int | None = None,
    now: datetime | None = None,
) -> list[OrderOutbox]:
    """事务内抢占 PENDING 行（``FOR UPDATE SKIP LOCKED`` + lease）。

    返回的行已提交为 CLAIMED，调用方随后 publish；publish 结果用
    ``mark_published`` / ``mark_publish_failed`` 条件写回。过期行先转 EXPIRED，
    本轮不会投递。
    """
    current = _now(now)
    limit = batch_size if batch_size is not None else settings.outbox_batch_size
    lease = lease_seconds if lease_seconds is not None else settings.outbox_lease_seconds
    if limit <= 0:
        raise ValueError("outbox batch_size 必须为正")

    async with database.session() as session:
        # 过期优先：到期的指令先进 EXPIRED，绝不投递；随后只回收失联租约。
        await _expire_due(session, current)
        await _release_expired_leases(session, current)
        picked_ids = list(
            (
                await session.execute(
                    select(OrderOutbox.id)
                    .where(
                        OrderOutbox.status == STATUS_PENDING,
                        OrderOutbox.next_attempt_at <= current,
                        or_(
                            OrderOutbox.lease_expires_at.is_(None),
                            OrderOutbox.lease_expires_at < current,
                        ),
                    )
                    .order_by(OrderOutbox.next_attempt_at, OrderOutbox.id)
                    .limit(limit)
                    .with_for_update(skip_locked=True)
                )
            )
            .scalars()
            .all()
        )
        if not picked_ids:
            return []
        result = await session.execute(
            update(OrderOutbox)
            .where(
                OrderOutbox.id.in_(picked_ids),
                OrderOutbox.status == STATUS_PENDING,
                OrderOutbox.next_attempt_at <= current,
                or_(
                    OrderOutbox.lease_expires_at.is_(None),
                    OrderOutbox.lease_expires_at < current,
                ),
            )
            .values(
                status=STATUS_CLAIMED,
                lease_owner=lease_owner,
                lease_expires_at=current + timedelta(seconds=lease),
                attempt_count=OrderOutbox.attempt_count + 1,
                updated_at=current,
            )
            .returning(OrderOutbox.id)
        )
        claimed_ids = [int(row[0]) for row in result.all()]
        if not claimed_ids:
            return []
        rows = list(
            (
                await session.execute(
                    select(OrderOutbox)
                    .where(OrderOutbox.id.in_(claimed_ids))
                    .order_by(OrderOutbox.id)
                )
            )
            .scalars()
            .all()
        )
        return rows


async def mark_published(
    outbox_id: str,
    *,
    lease_owner: str | None = None,
    now: datetime | None = None,
) -> bool:
    """CLAIMED → PUBLISHED（Redis publish 成功）。条件更新，失败返回 False。"""
    current = _now(now)
    async with database.session() as session:
        statement = update(OrderOutbox).where(
            OrderOutbox.outbox_id == outbox_id,
            OrderOutbox.status == STATUS_CLAIMED,
        )
        if lease_owner is not None:
            statement = statement.where(OrderOutbox.lease_owner == lease_owner)
        result = await session.execute(
            statement.values(
                status=STATUS_PUBLISHED,
                last_published_at=current,
                lease_owner=None,
                lease_expires_at=None,
                updated_at=current,
            )
        )
        return bool(getattr(result, "rowcount", 0))


async def mark_publish_failed(
    outbox_id: str,
    *,
    error: str,
    lease_owner: str | None = None,
    delay_seconds: float | None = None,
    max_attempts: int | None = None,
    max_age_seconds: int | None = None,
    cancel_max_age_seconds: int | None = None,
    now: datetime | None = None,
) -> bool:
    """publish 失败：CLAIMED → PENDING（退避）或 DEAD（尝试/年龄耗尽）。

    CANCEL 行的年龄上限取 ``OUTBOX_CANCEL_MAX_AGE_SECONDS``（默认 1800s），
    不能沿用 ORDER 的 300s，否则 gateway 离线 5 分钟就把合法撤单判 DEAD
    （§23.6/INV-O4A-6）。
    """
    current = _now(now)
    attempt_limit = max_attempts if max_attempts is not None else settings.outbox_max_attempts
    age_limit = (
        max_age_seconds if max_age_seconds is not None else settings.outbox_max_age_seconds
    )
    cancel_age_limit = (
        cancel_max_age_seconds
        if cancel_max_age_seconds is not None
        else settings.outbox_cancel_max_age_seconds
    )
    async with database.session() as session:
        statement = select(OrderOutbox).where(
            OrderOutbox.outbox_id == outbox_id,
            OrderOutbox.status == STATUS_CLAIMED,
        )
        if lease_owner is not None:
            statement = statement.where(OrderOutbox.lease_owner == lease_owner)
        row = (await session.execute(statement.with_for_update())).scalar_one_or_none()
        if row is None:
            return False

        if str(row.command_type or COMMAND_ORDER) == COMMAND_CANCEL:
            age_limit = cancel_age_limit
        age_seconds = (current - row.created_at).total_seconds()
        exhausted = row.attempt_count >= attempt_limit or age_seconds >= age_limit
        if exhausted:
            values: dict[str, Any] = {
                "status": STATUS_DEAD,
                "terminal_at": current,
                "result_code": "MAX_ATTEMPTS",
                "last_error": error,
                "lease_owner": None,
                "lease_expires_at": None,
                "updated_at": current,
            }
        else:
            delay = (
                delay_seconds
                if delay_seconds is not None
                else backoff_delay(row.attempt_count)
            )
            values = {
                "status": STATUS_PENDING,
                "next_attempt_at": current + timedelta(seconds=max(0.0, delay)),
                "last_error": error,
                "lease_owner": None,
                "lease_expires_at": None,
                "updated_at": current,
            }

        condition = update(OrderOutbox).where(
            OrderOutbox.id == row.id,
            OrderOutbox.status == STATUS_CLAIMED,
        )
        if lease_owner is not None:
            condition = condition.where(OrderOutbox.lease_owner == lease_owner)
        result = await session.execute(condition.values(**values))
        return bool(getattr(result, "rowcount", 0))


async def mark_ack(
    outbox_id: str,
    *,
    result_code: str = "EXECUTED",
    now: datetime | None = None,
) -> bool:
    """非终态 → ACKED（出口已占位并接管）。重复 ack 不覆盖终态。

    源状态覆盖全部非终态：gateway 收到消息时 dispatcher 可能还没写
    ``mark_published``（行仍是 CLAIMED），或 ack 超时已把行退回 PENDING；
    这两种情况下 ack 仍是“出口已受理”的权威结论，必须能落库（否则会反复
    重发）。终态行绝不覆盖。
    """
    current = _now(now)
    async with database.session() as session:
        result = await session.execute(
            update(OrderOutbox)
            .where(
                OrderOutbox.outbox_id == outbox_id,
                OrderOutbox.status.in_(ACTIVE_STATUSES),
            )
            .values(
                status=STATUS_ACKED,
                last_ack_at=current,
                terminal_at=current,
                result_code=result_code,
                lease_owner=None,
                lease_expires_at=None,
                updated_at=current,
            )
        )
        return bool(getattr(result, "rowcount", 0))


async def mark_reject(
    outbox_id: str,
    *,
    result_code: str,
    error: str | None = None,
    now: datetime | None = None,
) -> bool:
    """非终态 → REJECTED（出口前业务拒绝）。终态不被重复覆盖。

    源状态与 ``mark_ack`` 同口径（PENDING/CLAIMED/PUBLISHED）：只要 gateway
    已判定业务拒绝，就必须落终态停止重发，不能因 dispatcher 尚未
    ``mark_published`` 而丢结论。
    """
    current = _now(now)
    async with database.session() as session:
        values: dict[str, Any] = {
            "status": STATUS_REJECTED,
            "terminal_at": current,
            "result_code": result_code,
            "lease_owner": None,
            "lease_expires_at": None,
            "updated_at": current,
        }
        if error is not None:
            values["last_error"] = error
        result = await session.execute(
            update(OrderOutbox)
            .where(
                OrderOutbox.outbox_id == outbox_id,
                OrderOutbox.status.in_(ACTIVE_STATUSES),
            )
            .values(**values)
        )
        return bool(getattr(result, "rowcount", 0))


async def mark_expired(
    outbox_id: str,
    *,
    result_code: str = "ORDER_EXPIRED",
    now: datetime | None = None,
) -> bool:
    """单个非终态行 → EXPIRED（不做投递）。"""
    current = _now(now)
    async with database.session() as session:
        result = await session.execute(
            update(OrderOutbox)
            .where(
                OrderOutbox.outbox_id == outbox_id,
                OrderOutbox.status.in_(ACTIVE_STATUSES),
            )
            .values(
                status=STATUS_EXPIRED,
                terminal_at=current,
                result_code=result_code,
                lease_owner=None,
                lease_expires_at=None,
                updated_at=current,
            )
        )
        return bool(getattr(result, "rowcount", 0))


async def mark_dead(
    outbox_id: str,
    *,
    result_code: str,
    error: str | None = None,
    now: datetime | None = None,
) -> bool:
    """非终态行 → DEAD（重试耗尽/毒 payload/孤儿占位），不自动复活。"""
    current = _now(now)
    async with database.session() as session:
        values: dict[str, Any] = {
            "status": STATUS_DEAD,
            "terminal_at": current,
            "result_code": result_code,
            "lease_owner": None,
            "lease_expires_at": None,
            "updated_at": current,
        }
        if error is not None:
            values["last_error"] = error
        result = await session.execute(
            update(OrderOutbox)
            .where(
                OrderOutbox.outbox_id == outbox_id,
                OrderOutbox.status.in_(ACTIVE_STATUSES),
            )
            .values(**values)
        )
        return bool(getattr(result, "rowcount", 0))


async def cancel_active_strategy_outbox(
    session: AsyncSession,
    *,
    result_code: str,
    instance_id: str | None = None,
    account_id: int | None = None,
    signal_ids: Sequence[str] | None = None,
    actor: str = "system",
    trigger: str = "PRODUCER_CANCEL",
    now: datetime | None = None,
) -> int:
    """同事务取消策略**下单**未投递 outbox（``PENDING``/``CLAIMED``，INV-O2-6）。

    producer 侧停止/删除/账号切换/重启收敛调用本函数；``PUBLISHED`` 行绝不
    在这里取消——它可能已在 gateway 队列，由 gateway intent 门控与 expiry
    收敛（§22.6），否则会出现“producer 写 CANCELLED 但订单已执行”的撕裂。

    只匹配 ``command_type=ORDER``：CANCEL 行是 reduce-only 降风险动作
    （F-09 决策 B），不属于生产者取消范围（设计 §22.6/§23.2.4），且与目标
    订单共享 ``source=STRATEGY``/``instance_id``，不过滤会被停止/停用误取消，
    导致撤单永远不到 gateway。CANCEL 行只能由 gateway intent 门控/expiry 收敛。

    至少需要一个限定条件（``instance_id``/``account_id``/``signal_ids``），
    防止误取消全表；``signal_ids`` 为空序列直接返回 0（不是“无过滤”）。
    只改状态不删行，``result_code`` 保留取消原因供排查。
    """
    if instance_id is None and account_id is None and signal_ids is None:
        raise ValueError("取消策略 outbox 必须指定 instance_id/account_id/signal_ids")
    if signal_ids is not None and not signal_ids:
        return 0

    current = _now(now)
    conditions = [
        OrderOutbox.command_type == COMMAND_ORDER,
        OrderOutbox.source == STRATEGY_SOURCE,
        OrderOutbox.status.in_(CANCELLABLE_STATUSES),
    ]
    if instance_id is not None:
        conditions.append(OrderOutbox.instance_id == instance_id)
    if account_id is not None:
        conditions.append(OrderOutbox.account_id == account_id)
    if signal_ids is not None:
        conditions.append(OrderOutbox.signal_id.in_(tuple(signal_ids)))

    result = await session.execute(
        update(OrderOutbox)
        .where(*conditions)
        .values(
            status=STATUS_CANCELLED,
            terminal_at=current,
            result_code=result_code,
            lease_owner=None,
            lease_expires_at=None,
            updated_at=current,
        )
    )
    count = int(getattr(result, "rowcount", 0) or 0)
    if not count:
        return 0
    logger.info(
        "outbox 策略单 producer 取消 count=%s instance=%s account=%s result_code=%s",
        count,
        instance_id,
        account_id,
        result_code,
    )
    session.add(
        AuditLog(
            action=AUDIT_OUTBOX_CANCELLED,
            actor=actor,
            detail={
                "trigger": trigger,
                "instance_id": instance_id,
                "account_id": account_id,
                "result_code": result_code,
                "cancelled": count,
                "signal_ids": list(signal_ids)[:20] if signal_ids is not None else None,
            },
        )
    )
    return count


async def cancel_outbox_for_terminal_intents(
    session: AsyncSession,
    *,
    instance_id: str,
    result_code: str = CANCELLED_INTENT_NOT_ACTIVE,
    actor: str = "system",
    now: datetime | None = None,
) -> int:
    """取消“关联 intent 已终态”的未投递策略 outbox（DRAINING/运行期兜底）。

    运行期（DRAINING/账号切换/异常取消）可能把 intent 置终态而没有经过
    ``strategy_intent_service`` 的维护入口；此时仍在 PENDING/CLAIMED 的
    outbox 必须一起取消，避免 dispatcher 继续投递已作废意图。按
    ``instance_id + signal_id → intent_id`` 关联，只匹配
    ``CANCELLED/REJECTED/SUPERSEDED``，``EXECUTING/UNKNOWN/EXECUTED`` 不匹配。
    """
    current = _now(now)
    terminal_intent = (
        select(StrategyOrderIntent.intent_id)
        .where(
            StrategyOrderIntent.instance_id == instance_id,
            StrategyOrderIntent.intent_id == OrderOutbox.signal_id,
            StrategyOrderIntent.status.in_(TERMINAL_INTENT_STATUSES),
        )
        .exists()
    )
    result = await session.execute(
        update(OrderOutbox)
        .where(
            OrderOutbox.source == STRATEGY_SOURCE,
            OrderOutbox.instance_id == instance_id,
            OrderOutbox.status.in_(CANCELLABLE_STATUSES),
            OrderOutbox.signal_id.is_not(None),
            terminal_intent,
        )
        .values(
            status=STATUS_CANCELLED,
            terminal_at=current,
            result_code=result_code,
            lease_owner=None,
            lease_expires_at=None,
            updated_at=current,
        )
    )
    count = int(getattr(result, "rowcount", 0) or 0)
    if not count:
        return 0
    logger.info(
        "outbox 策略单因 intent 已终态取消 count=%s instance=%s", count, instance_id
    )
    session.add(
        AuditLog(
            action=AUDIT_OUTBOX_CANCELLED,
            actor=actor,
            detail={
                "trigger": "TERMINAL_INTENT",
                "instance_id": instance_id,
                "result_code": result_code,
                "cancelled": count,
            },
        )
    )
    return count


async def requeue(
    outbox_id: str,
    *,
    force: bool = False,
    expires_at: datetime | None = None,
    now: datetime | None = None,
) -> bool:
    """DEAD → PENDING 的手工重放骨架（设计 §6.4，O3 才暴露接口）。

    只允许 DEAD；账号已删除（``account_id IS NULL``）拒绝；已过期必须
    ``force`` 二次确认。

    ``force`` 不是“无视过期直接复活”：过期行重放时必须重开有效期，否则
    ``claim`` 前的 ``expire_due`` 会立即把它再次置 EXPIRED（重放无效）。
    重开方式：

    - 调用方显式传 ``expires_at``（必须晚于当前时间）→ 用新值（O3 接口
      负责审计；这是重放“已过期/临期”指令的唯一正确方式）；
    - 只传 ``force=True`` → 沿用该行原始 TTL（``expires_at - created_at``）
      从当前时刻重开，保留原指令设计窗口；
    - 未过期行重放不改变 ``expires_at``（除非显式传值）。
    """
    current = _now(now)
    requested_expires = (
        _require_aware(expires_at, "expires_at") if expires_at is not None else None
    )
    if requested_expires is not None and requested_expires <= current:
        raise ValueError("outbox requeue expires_at 必须晚于当前时间")
    async with database.session() as session:
        row = (
            await session.execute(
                select(OrderOutbox)
                .where(OrderOutbox.outbox_id == outbox_id, OrderOutbox.status == STATUS_DEAD)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            return False
        if row.account_id is None:
            logger.warning("outbox 重放拒绝：账号已删除 outbox_id=%s", outbox_id)
            return False
        is_expired = row.expires_at <= current
        if is_expired and not force:
            return False
        effective_expires = row.expires_at
        if requested_expires is not None:
            effective_expires = requested_expires
        elif is_expired:
            original_ttl = row.expires_at - row.created_at
            if original_ttl <= timedelta(0):
                original_ttl = timedelta(
                    seconds=max(1, int(settings.outbox_manual_ttl_seconds))
                )
            effective_expires = current + original_ttl
            logger.info(
                "outbox 手工重放重开有效期 outbox_id=%s expires_at=%s",
                outbox_id,
                effective_expires.isoformat(),
            )
        result = await session.execute(
            update(OrderOutbox)
            .where(OrderOutbox.id == row.id, OrderOutbox.status == STATUS_DEAD)
            .values(
                status=STATUS_PENDING,
                attempt_count=0,
                next_attempt_at=current,
                expires_at=effective_expires,
                terminal_at=None,
                result_code=None,
                last_error=None,
                lease_owner=None,
                lease_expires_at=None,
                updated_at=current,
            )
        )
        return bool(getattr(result, "rowcount", 0))


async def purge_terminal(
    *,
    retention_days: int | None = None,
    now: datetime | None = None,
) -> int:
    """删除超过保留期的终态行；非终态行永不匹配（INV-O3）。

    ``terminal_at`` 为空的终态行不删除（不猜时间），留给人工排查。
    """
    current = _now(now)
    days = retention_days if retention_days is not None else settings.outbox_retention_days
    cutoff = current - timedelta(days=days)
    async with database.session() as session:
        result = await session.execute(
            delete(OrderOutbox).where(
                OrderOutbox.status.in_(TERMINAL_STATUSES),
                OrderOutbox.terminal_at.is_not(None),
                OrderOutbox.terminal_at < cutoff,
            )
        )
        count = int(getattr(result, "rowcount", 0) or 0)
        if count:
            logger.info("outbox 终态清理 count=%s cutoff=%s", count, cutoff.isoformat())
        return count


__all__ = [
    "ACTIVE_STATUSES",
    "AUDIT_OUTBOX_CANCELLED",
    "CANCELLABLE_STATUSES",
    "CANCELLED_ACCOUNT_INACTIVE",
    "CANCELLED_INSTANCE_STOPPED",
    "CANCELLED_INTENT_NOT_ACTIVE",
    "CANCELLED_RESTART_DROPPED",
    "COMMAND_CANCEL",
    "COMMAND_ORDER",
    "REQUEST_FINGERPRINT_FIELDS",
    "CancelTargetUnavailableError",
    "STATUS_ACKED",
    "STATUS_CANCELLED",
    "STATUS_CLAIMED",
    "STATUS_DEAD",
    "STATUS_EXPIRED",
    "STATUS_PENDING",
    "STATUS_PUBLISHED",
    "STATUS_REJECTED",
    "STRATEGY_SOURCE",
    "SUBMITTED_ORDER_STATUSES",
    "TERMINAL_INTENT_STATUSES",
    "TERMINAL_ORDER_STATUSES",
    "TERMINAL_STATUSES",
    "backoff_delay",
    "cancel_active_strategy_outbox",
    "cancel_outbox_for_terminal_intents",
    "claim",
    "enqueue",
    "enqueue_cancel",
    "expire_due",
    "fingerprint_diff_fields",
    "get",
    "get_active_cancel",
    "get_by_client_request_id",
    "mark_ack",
    "mark_dead",
    "mark_expired",
    "mark_publish_failed",
    "mark_published",
    "mark_reject",
    "normalize_decimal",
    "normalize_request_payload",
    "order_id_for",
    "purge_terminal",
    "request_fingerprint",
    "release_expired_leases",
    "requeue",
    "requeue_ack_timeouts",
]
