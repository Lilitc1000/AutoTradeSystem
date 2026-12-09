"""保护单数量同步标记与解析（G-01-E3-C2）。

新单宽限/成交扩量 Redis 标记、权威持仓量解析、数量展示格式与 deferred
风险事件都集中在此模块。标记读写失败只告警（进程内限频），数量不可信时
一律 fail-closed 交给调用方 deferred，绝不误缩。
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import monotonic
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from futures_trading.common.risk_severity import RiskSeverity

from ....common.contract_key import contract_key
from ....common.settings import settings
from ....common.types import ZERO
from ...infrastructure.persistence.models import ProtectiveOrder, RiskEvent
from .models import PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS

logger = logging.getLogger(__name__)

# B-020：部分平仓后按权威持仓缩量 ARMED 保护单（只缩不增）。
# 审计与 flat sweep 分开，便于追溯是“归零撤销”还是“剩余持仓缩量”。
AUDIT_PROTECTIVE_QUANTITY_SYNC = "protective.quantity.sync"
QUANTITY_SYNC_SKIP_FLAT = "FLAT"
QUANTITY_SYNC_SKIP_OCO_NOT_ARMED = "OCO_GROUP_NOT_ARMED"
QUANTITY_SYNC_SKIP_GROUP_BLOCKED = "GROUP_BLOCKED"
# B-020 P1：新单/滞后快照宽限。刚创建的保护单（created_at）不得被同一轮
# 旧持仓快照缩回；成交扩量（FillWriter 按累计成交量扩大）单独用 Redis 短期
# 标记表达，**不再依赖 updated_at**——trailing/策略高频改价会持续刷新
# updated_at，用它做宽限会导致部分平仓后的保护单长期不缩。
QUANTITY_SYNC_SKIP_NEW_ORDER_GRACE = "NEW_ORDER_GRACE"
QUANTITY_SYNC_DEFERRED_SCOPE_UNAVAILABLE = "SCOPE_QUANTITY_UNAVAILABLE"
QUANTITY_SYNC_DEFERRED_SCOPE_INVALID = "SCOPE_QUANTITY_INVALID"
QUANTITY_SYNC_DEFERRED_INSTANCE_UNAVAILABLE = "INSTANCE_QUANTITY_UNAVAILABLE"
QUANTITY_SYNC_DEFERRED_INSTANCE_INVALID = "INSTANCE_QUANTITY_INVALID"
QUANTITY_SYNC_DEFERRED_GROUP = "GROUP_DEFERRED"
# 数量扩大标记读取失败（Redis 不可用）：该批行全部 deferred，宁可晚缩也不误缩。
QUANTITY_SYNC_DEFERRED_MARKER_UNAVAILABLE = "QUANTITY_MARKER_UNAVAILABLE"
# 同一 scope/原因 60s 内只写一条 RiskEvent，避免高频快照刷屏；写入失败不影响收敛。
PROTECTIVE_QUANTITY_SYNC_RULE = "PROTECTIVE_QUANTITY_SYNC"
PROTECTIVE_QUANTITY_SYNC_THROTTLE_SECONDS = 60.0
PROTECTIVE_QUANTITY_SYNC_SEVERITY = RiskSeverity.MEDIUM
# B-020 P1：成交扩量短期标记。FillWriter 按累计成交量扩大 ARMED 保护单后
# 写 `{prefix}:protective:qty_expanded:<protective_id>`，覆盖“柜台持仓快照
# 尚未反映新成交”的窗口；TTL = 平仓宽限 + 30s 余量。仅数量扩大时写，改价/
# trailing/策略改价不写，避免高频更新把宽限无限续期。
PROTECTIVE_QTY_EXPANDED_MARKER_TTL_SECONDS = PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS + 30.0
# 标记读写不得拖慢成交/保护单主流程：短超时，异常只告警（限频）。
PROTECTIVE_MARKER_REDIS_TIMEOUT_SECONDS = 0.5


def _protective_order_within_new_order_grace(
    row: ProtectiveOrder, cutoff: datetime
) -> bool:
    """保护单是否处于新单宽限内（B-020 P1）。

    只认 ``created_at``：``updated_at`` 会被 trailing/策略高频改价持续刷新，
    若据此宽限，部分平仓后的保护单会被永久续期而不缩量。成交扩量改由
    ``_mark_quantity_expanded`` 写短期 Redis 标记单独表达。``created_at``
    缺失 fail-closed 视为在宽限内；naive 时间按 UTC 处理，与
    ``cancel_flat_armed_protectives`` 的 ``created_at`` 判定一致。
    """
    created_at = row.created_at
    if created_at is None:
        return True
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    return created_at > cutoff


_MARKER_WARN_LAST: dict[str, float] = {}


def _warn_marker_issue(action: str, exc: object) -> None:
    """标记读写失败告警（进程内限频，避免每个成交/每轮 sweep 刷屏）。"""
    now = monotonic()
    if now - _MARKER_WARN_LAST.get(action, 0.0) < PROTECTIVE_QUANTITY_SYNC_THROTTLE_SECONDS:
        return
    _MARKER_WARN_LAST[action] = now
    logger.warning(
        "保护单数量扩大标记%s失败（%.0fs 内只告警一次）：%s",
        action,
        PROTECTIVE_QUANTITY_SYNC_THROTTLE_SECONDS,
        exc,
    )


def _quantity_expanded_marker_key(protective_id: str) -> str:
    return f"{settings.redis_key_prefix}:protective:qty_expanded:{protective_id}"


def _marker_redis_client() -> Any:
    """成交扩量标记专用短超时 Redis client（调用方负责 ``aclose``）。"""
    import redis.asyncio as redis  # noqa: PLC0415 - 仅标记读写路径需要

    return redis.from_url(
        settings.redis_url,
        decode_responses=True,
        socket_connect_timeout=PROTECTIVE_MARKER_REDIS_TIMEOUT_SECONDS,
        socket_timeout=PROTECTIVE_MARKER_REDIS_TIMEOUT_SECONDS,
    )


async def _mark_quantity_expanded(protective_id: str) -> None:
    """成交扩量后写短期标记；失败只告警，绝不阻断成交/保护单主流程。"""
    client = None
    try:
        client = _marker_redis_client()
        await client.set(
            _quantity_expanded_marker_key(protective_id),
            "1",
            ex=int(PROTECTIVE_QTY_EXPANDED_MARKER_TTL_SECONDS),
        )
    except Exception as exc:  # noqa: BLE001 - 标记失败不得阻断成交落库
        _warn_marker_issue("写入", exc)
    finally:
        if client is not None:
            with contextlib.suppress(Exception):
                await client.aclose()


async def _read_quantity_expanded_markers(
    protective_ids: Iterable[str],
) -> dict[str, bool] | None:
    """批量读取成交扩量标记（``None`` = Redis 读取失败）。

    缺失 key 视为无标记；读取失败返回 ``None``，调用方必须 fail-closed 跳过
    缩量（不可把“读不到”当成“没扩量”误缩）。
    """
    ids = list(dict.fromkeys(protective_ids))
    if not ids:
        return {}
    client = None
    try:
        client = _marker_redis_client()
        values = await client.mget(
            [_quantity_expanded_marker_key(pid) for pid in ids]
        )
    except Exception as exc:  # noqa: BLE001 - 读取失败由调用方 fail-closed
        _warn_marker_issue("读取", exc)
        return None
    finally:
        if client is not None:
            with contextlib.suppress(Exception):
                await client.aclose()
    return {pid: bool(value) for pid, value in zip(ids, values, strict=True)}


def _parse_authoritative_quantity(value: object) -> tuple[Decimal | None, str]:
    """权威持仓量解析：``(quantity, state)``，state ∈ ok/flat/invalid。

    只接受有限数；0 归 flat（由 flat sweep 撤销，缩量 helper 不写 0）；
    负数/小数无法解释为持仓手数，归 invalid 并 fail-closed。
    """
    try:
        quantity = Decimal(str(value))
    except (ArithmeticError, ValueError, TypeError):
        return None, "invalid"
    if not quantity.is_finite():
        return None, "invalid"
    if quantity == ZERO:
        return ZERO, "flat"
    if quantity < ZERO or quantity != quantity.to_integral_value():
        return None, "invalid"
    return quantity, "ok"


def _quantity_text(value: Decimal | None) -> str | None:
    return format(Decimal(value).normalize(), "f") if value is not None else None


async def _note_quantity_sync_deferred(
    session: AsyncSession,
    *,
    account_id: int,
    contract: str,
    position_direction: str,
    instance_id: str | None,
    reason: str,
    source: str | None,
    snapshot_at: datetime | None,
    protective_ids: list[str],
) -> None:
    """写数量收敛 deferred 风险事件（同账号/合约/方向/实例/原因 60s 节流）。

    与 ``record_strategy_protective_update_rejection`` 一样，证据写入失败只告警，
    绝不把调用方（成交落库/对账/保护单触发）拖垮。
    """
    scope_key = contract_key(contract)
    detail = {
        "account_id": account_id,
        "contract": contract,
        "contract_key": scope_key,
        "position_direction": str(position_direction),
        "instance_id": instance_id,
        "reason": reason,
        "source": source,
        "snapshot_at": snapshot_at.isoformat() if snapshot_at is not None else None,
        "protective_ids": protective_ids,
    }
    try:
        since = datetime.now(UTC) - timedelta(
            seconds=PROTECTIVE_QUANTITY_SYNC_THROTTLE_SECONDS
        )
        stmt = select(RiskEvent.id).where(
            RiskEvent.rule == PROTECTIVE_QUANTITY_SYNC_RULE,
            RiskEvent.created_at >= since,
            RiskEvent.detail["account_id"].astext == str(account_id),
            RiskEvent.detail["contract_key"].astext == scope_key,
            RiskEvent.detail["position_direction"].astext == str(position_direction),
            RiskEvent.detail["reason"].astext == reason,
        )
        if instance_id is None:
            stmt = stmt.where(RiskEvent.instance_id.is_(None))
        else:
            stmt = stmt.where(RiskEvent.instance_id == str(instance_id))
        if (await session.execute(stmt.limit(1))).first() is not None:
            return
        session.add(
            RiskEvent(
                rule=PROTECTIVE_QUANTITY_SYNC_RULE,
                severity=PROTECTIVE_QUANTITY_SYNC_SEVERITY,
                instance_id=instance_id,
                detail=detail,
            )
        )
    except Exception as exc:  # noqa: BLE001 - 证据写入失败不得拖垮持仓收敛调用方
        logger.warning(
            "保护单数量收敛 deferred RiskEvent 写入失败（account=%s contract=%s reason=%s）：%s",
            account_id,
            contract,
            reason,
            exc,
        )
