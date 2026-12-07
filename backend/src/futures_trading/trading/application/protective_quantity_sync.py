"""部分平仓后按权威持仓缩量保护单（G-01-E3-C4）。

B-020：只在成功柜台快照后统一收敛；只缩不增、同值幂等、OCO 组取最小值
同值、换月/新单宽限/成交扩量标记跳过，读不到权威量一律 deferred。调用方
负责事务提交，本模块只写 ``quantity/updated_at`` 与审计。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...common.contract_key import contract_key
from ...common.types import ZERO
from ..infrastructure.persistence.models import AuditLog, ProtectiveOrder
from .protective_flat_sweep import (
    AUTO_CANCEL_SKIP_ROLL_IN_PROGRESS,
    AUTO_CANCEL_SKIP_ROLL_ROW,
    _roll_skip_index,
)
from .protective_models import PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS
from .protective_quantity_markers import (
    AUDIT_PROTECTIVE_QUANTITY_SYNC,
    QUANTITY_SYNC_DEFERRED_GROUP,
    QUANTITY_SYNC_DEFERRED_INSTANCE_INVALID,
    QUANTITY_SYNC_DEFERRED_INSTANCE_UNAVAILABLE,
    QUANTITY_SYNC_DEFERRED_MARKER_UNAVAILABLE,
    QUANTITY_SYNC_DEFERRED_SCOPE_INVALID,
    QUANTITY_SYNC_DEFERRED_SCOPE_UNAVAILABLE,
    QUANTITY_SYNC_SKIP_FLAT,
    QUANTITY_SYNC_SKIP_GROUP_BLOCKED,
    QUANTITY_SYNC_SKIP_NEW_ORDER_GRACE,
    QUANTITY_SYNC_SKIP_OCO_NOT_ARMED,
    _note_quantity_sync_deferred,
    _parse_authoritative_quantity,
    _protective_order_within_new_order_grace,
    _quantity_text,
    _read_quantity_expanded_markers,
)

logger = logging.getLogger(__name__)


@dataclass
class _QuantitySyncLeg:
    """数量收敛的单腿中间态（用于 OCO 组内统一取最小值）。"""

    row: ProtectiveOrder
    candidate: Decimal | None = None
    scope_quantity: Decimal | None = None
    skip: dict[str, Any] | None = None
    deferred: dict[str, Any] | None = None


async def sync_armed_protective_quantities(
    session: AsyncSession,
    *,
    account_id: int,
    scope_totals: Mapping[tuple[str, str], Decimal],
    instance_totals: Mapping[tuple[str, str, str], Decimal] | None = None,
    resolve_instance_total: Callable[
        [str, str, str], Awaitable[Decimal | None]
    ]
    | None = None,
    source: str | None,
    now: datetime,
    snapshot_at: datetime | None = None,
    skip_all_roll_rows: bool = False,
) -> dict[str, list[dict[str, Any]]]:
    """按权威剩余持仓单调缩量 ARMED 保护单（B-020，调用方负责提交事务）。

    ``scope_totals`` = 成功柜台快照解析出的 ``(contract, direction) → 累计持仓``
    （含 0；0 由 flat sweep 撤销，本 helper 跳过）。手工单（``instance_id`` 空）
    用 scope 口径；策略单（``instance_id`` 非空）只认实例持仓：

    - 生产路径提供 ``resolve_instance_total`` 按需解析（异常/None → 该组 deferred）；
    - ``instance_totals`` 仅供测试直接注入策略实例持仓（生产不传）；
    - 两者都缺失 → 策略单 deferred，绝不用账号持仓替代实例持仓（INV-B020-03）。

    行为边界：

    - 只缩不增（``quantity = min(quantity, 持仓)``）；同值不写库、不写审计；
    - 新单宽限：``created_at`` 晚于 ``now - PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS``
      的 ARMED 行跳过（``NEW_ORDER_GRACE``），不写数量/审计/0；``created_at``
      缺失 fail-closed 同样跳过。**不再用 ``updated_at``**（trailing/策略改价会持续刷新它）；
    - 成交扩量标记：``_upsert_bracket``（经 ``upsert_bracket_from_fill``，含
      resync 路径）数量扩大时写 ``{prefix}:protective:qty_expanded:<protective_id>``
      （TTL = 宽限 + 余量），带标记的行按 ``NEW_ORDER_GRACE`` 跳过；标记不存在且
      ``created_at`` 已超宽限 → 可缩。Redis 读取失败 → 本批全部 deferred
      （``QUANTITY_MARKER_UNAVAILABLE``），宁可晚缩也不误缩；读写失败只告警/限频
      风险事件，不阻断调用方；
    - OCO 组存在非 ARMED 腿 → 整组跳过；组内取候选最小值，所有被缩腿同值；
    - 零/负持仓：0 由 flat sweep 处理（本 helper 0 行写入），负数为非法 deferred；
    - 非终态换月计划 scope 或任何 ``roll_plan_id`` 行跳过，与
      ``cancel_flat_armed_protectives`` 同边界；``skip_all_roll_rows`` 仅供测试
      复现人工路径边界（生产 sweep 不传）；
    - 目标行 ``SELECT ... FOR UPDATE``，只写 ``quantity/updated_at``；
    - 快照缺 scope/实例持仓不可得/非法量 → deferred + 限频 ``RiskEvent``，不猜不缩；
    - 实际缩量逐行写 ``AuditLog(action="protective.quantity.sync")``。

    返回 ``{"updated": [...], "skipped": [...], "deferred": [...]}``；所有 detail
    都可供调用方汇总/测试断言，事务内已 flush。
    """
    account_id = int(account_id)
    normalized_scope_totals: dict[tuple[str, str], Decimal] = {
        (contract_key(contract), str(direction)): Decimal(str(quantity))
        for (contract, direction), quantity in scope_totals.items()
    }
    normalized_instance_totals: dict[tuple[str, str, str], Decimal] | None = None
    if instance_totals is not None:
        normalized_instance_totals = {
            (str(instance_id), contract_key(contract), str(direction)): Decimal(
                str(quantity)
            )
            for (instance_id, contract, direction), quantity in instance_totals.items()
        }
    stmt = select(ProtectiveOrder).where(
        ProtectiveOrder.account_id == account_id,
        ProtectiveOrder.status == "ARMED",
    )
    rows = list(
        (
            await session.execute(
                stmt.order_by(ProtectiveOrder.id).with_for_update()
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return {"updated": [], "skipped": [], "deferred": []}

    active_plan_ids, roll_scopes = await _roll_skip_index(session, account_id)
    cutoff = now - timedelta(seconds=PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS)
    # 批量读成交扩量标记；None = Redis 读取失败 → 整批 fail-closed 不缩。
    markers = await _read_quantity_expanded_markers(
        row.protective_id for row in rows
    )
    instance_cache: dict[tuple[str, str, str], object] = {}
    legs: list[_QuantitySyncLeg] = []
    for row in rows:
        scope = (contract_key(row.contract), str(row.position_direction))
        leg = _QuantitySyncLeg(row=row)
        if markers is None:
            leg.deferred = _quantity_sync_row_detail(
                row,
                account_id,
                source=source,
                snapshot_at=snapshot_at,
                reason=QUANTITY_SYNC_DEFERRED_MARKER_UNAVAILABLE,
            )
            legs.append(leg)
            continue
        if markers.get(row.protective_id):
            # 成交刚扩大了保护量，旧持仓快照可能尚未反映新成交；等标记过期后再缩。
            leg.skip = _quantity_sync_row_detail(
                row,
                account_id,
                source=source,
                snapshot_at=snapshot_at,
                reason=QUANTITY_SYNC_SKIP_NEW_ORDER_GRACE,
            )
            legs.append(leg)
            continue
        if _protective_order_within_new_order_grace(row, cutoff):
            leg.skip = _quantity_sync_row_detail(
                row,
                account_id,
                source=source,
                snapshot_at=snapshot_at,
                reason=QUANTITY_SYNC_SKIP_NEW_ORDER_GRACE,
            )
            legs.append(leg)
            continue
        if scope in roll_scopes:
            leg.skip = _quantity_sync_row_detail(
                row,
                account_id,
                source=source,
                snapshot_at=snapshot_at,
                reason=AUTO_CANCEL_SKIP_ROLL_IN_PROGRESS,
                roll_plan_id=roll_scopes[scope],
            )
            legs.append(leg)
            continue
        if row.roll_plan_id is not None and (
            skip_all_roll_rows or str(row.roll_plan_id) in active_plan_ids
        ):
            leg.skip = _quantity_sync_row_detail(
                row,
                account_id,
                source=source,
                snapshot_at=snapshot_at,
                reason=AUTO_CANCEL_SKIP_ROLL_ROW,
                roll_plan_id=str(row.roll_plan_id),
            )
            legs.append(leg)
            continue

        if row.instance_id:
            key = (
                str(row.instance_id),
                contract_key(row.contract),
                str(row.position_direction),
            )
            raw_total: object
            if normalized_instance_totals is not None:
                raw_total = normalized_instance_totals.get(key)
            elif resolve_instance_total is not None:
                if key not in instance_cache:
                    try:
                        resolved = await resolve_instance_total(
                            str(row.instance_id),
                            row.contract,
                            str(row.position_direction),
                        )
                    except Exception as exc:  # noqa: BLE001 - 实例口径不可得即 fail-closed
                        logger.warning(
                            "保护单数量收敛实例持仓读取失败（instance=%s contract=%s）：%s",
                            row.instance_id,
                            row.contract,
                            exc,
                        )
                        resolved = None
                    instance_cache[key] = resolved
                raw_total = instance_cache[key]
            else:
                raw_total = None
            if raw_total is None:
                leg.deferred = _quantity_sync_row_detail(
                    row,
                    account_id,
                    source=source,
                    snapshot_at=snapshot_at,
                    reason=QUANTITY_SYNC_DEFERRED_INSTANCE_UNAVAILABLE,
                )
                legs.append(leg)
                continue
            quantity, state = _parse_authoritative_quantity(raw_total)
            if state == "invalid":
                leg.deferred = _quantity_sync_row_detail(
                    row,
                    account_id,
                    source=source,
                    snapshot_at=snapshot_at,
                    reason=QUANTITY_SYNC_DEFERRED_INSTANCE_INVALID,
                    scope_quantity=raw_total,
                )
                legs.append(leg)
                continue
            if state == "flat":
                leg.skip = _quantity_sync_row_detail(
                    row,
                    account_id,
                    source=source,
                    snapshot_at=snapshot_at,
                    reason=QUANTITY_SYNC_SKIP_FLAT,
                    scope_quantity=ZERO,
                )
                legs.append(leg)
                continue
            leg.scope_quantity = quantity
        else:
            raw_total = normalized_scope_totals.get(scope)
            if raw_total is None:
                leg.deferred = _quantity_sync_row_detail(
                    row,
                    account_id,
                    source=source,
                    snapshot_at=snapshot_at,
                    reason=QUANTITY_SYNC_DEFERRED_SCOPE_UNAVAILABLE,
                )
                legs.append(leg)
                continue
            quantity, state = _parse_authoritative_quantity(raw_total)
            if state == "invalid":
                leg.deferred = _quantity_sync_row_detail(
                    row,
                    account_id,
                    source=source,
                    snapshot_at=snapshot_at,
                    reason=QUANTITY_SYNC_DEFERRED_SCOPE_INVALID,
                    scope_quantity=raw_total,
                )
                legs.append(leg)
                continue
            if state == "flat":
                leg.skip = _quantity_sync_row_detail(
                    row,
                    account_id,
                    source=source,
                    snapshot_at=snapshot_at,
                    reason=QUANTITY_SYNC_SKIP_FLAT,
                    scope_quantity=ZERO,
                )
                legs.append(leg)
                continue
            leg.scope_quantity = quantity
        leg.candidate = min(Decimal(row.quantity), cast(Decimal, leg.scope_quantity))
        legs.append(leg)

    # OCO 组存在非 ARMED 腿时整组不缩，避免只缩一腿造成组内不一致。
    oco_groups = {
        str(leg.row.oco_group) for leg in legs if leg.row.oco_group
    }
    not_armed_groups: set[str] = set()
    if oco_groups:
        not_armed_rows = (
            (
                await session.execute(
                    select(ProtectiveOrder.oco_group)
                    .where(
                        ProtectiveOrder.account_id == account_id,
                        ProtectiveOrder.status != "ARMED",
                        ProtectiveOrder.oco_group.in_(oco_groups),
                    )
                    .distinct()
                )
            )
            .scalars()
            .all()
        )
        not_armed_groups = {str(group) for group in not_armed_rows if group}

    groups: dict[str, list[_QuantitySyncLeg]] = {}
    for leg in legs:
        group_name = leg.row.oco_group or f"row:{leg.row.id}"
        groups.setdefault(group_name, []).append(leg)

    updated: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []
    risk_keys: set[tuple[str, str, str | None, str]] = set()
    for group_key, members in groups.items():
        blocking_skip = next((leg.skip for leg in members if leg.skip), None)
        if blocking_skip is not None:
            for leg in members:
                item = leg.skip or _quantity_sync_row_detail(
                    leg.row,
                    account_id,
                    source=source,
                    snapshot_at=snapshot_at,
                    reason=QUANTITY_SYNC_SKIP_GROUP_BLOCKED,
                    roll_plan_id=blocking_skip.get("roll_plan_id"),
                )
                skipped.append(item)
            continue
        if group_key in not_armed_groups:
            for leg in members:
                skipped.append(
                    _quantity_sync_row_detail(
                        leg.row,
                        account_id,
                        source=source,
                        snapshot_at=snapshot_at,
                        reason=QUANTITY_SYNC_SKIP_OCO_NOT_ARMED,
                    )
                )
            continue
        blocking_deferred = next(
            (leg.deferred for leg in members if leg.deferred), None
        )
        if blocking_deferred is not None:
            for leg in members:
                item = leg.deferred or _quantity_sync_row_detail(
                    leg.row,
                    account_id,
                    source=source,
                    snapshot_at=snapshot_at,
                    reason=QUANTITY_SYNC_DEFERRED_GROUP,
                )
                deferred.append(item)
                reason = str(item["reason"])
                risk_key = (
                    contract_key(item["contract"]),
                    str(item["position_direction"]),
                    item.get("instance_id"),
                    reason,
                )
                if risk_key in risk_keys:
                    continue
                risk_keys.add(risk_key)
                await _note_quantity_sync_deferred(
                    session,
                    account_id=account_id,
                    contract=str(item["contract"]),
                    position_direction=str(item["position_direction"]),
                    instance_id=item.get("instance_id"),
                    reason=reason,
                    source=source,
                    snapshot_at=snapshot_at,
                    protective_ids=[str(item["protective_id"])],
                )
            continue

        group_candidate = min(
            cast(Decimal, leg.candidate) for leg in members
        )
        for leg in members:
            before = Decimal(leg.row.quantity)
            if group_candidate >= before:
                continue
            leg.row.quantity = group_candidate
            leg.row.updated_at = now
            detail = _quantity_sync_row_detail(
                leg.row,
                account_id,
                source=source,
                snapshot_at=snapshot_at,
                scope_quantity=leg.scope_quantity,
                before_quantity=before,
                after_quantity=group_candidate,
            )
            session.add(
                AuditLog(
                    action=AUDIT_PROTECTIVE_QUANTITY_SYNC,
                    actor="trade_gateway",
                    detail=detail,
                )
            )
            updated.append(detail)
    if updated or skipped or deferred:
        await session.flush()
    return {"updated": updated, "skipped": skipped, "deferred": deferred}


def _quantity_sync_row_detail(
    row: ProtectiveOrder,
    account_id: int,
    *,
    source: str | None,
    snapshot_at: datetime | None,
    reason: str | None = None,
    roll_plan_id: str | None = None,
    scope_quantity: object | None = None,
    before_quantity: Decimal | None = None,
    after_quantity: Decimal | None = None,
) -> dict[str, Any]:
    """数量收敛 / 跳过 / deferred 的统一 detail 形状（审计与返回值共用）。"""
    detail: dict[str, Any] = {
        "protective_id": row.protective_id,
        "account_id": account_id,
        "contract": row.contract,
        "position_direction": row.position_direction,
        "instance_id": row.instance_id,
        "kind": row.kind,
        "oco_group": row.oco_group,
        "before_quantity": _quantity_text(before_quantity),
        "after_quantity": _quantity_text(after_quantity),
        "scope_quantity": (
            _quantity_text(
                Decimal(str(scope_quantity))
            )
            if scope_quantity is not None
            else None
        ),
        "source": source,
        "snapshot_at": snapshot_at.isoformat() if snapshot_at is not None else None,
        "deferred_reason": None,
    }
    if reason is not None:
        detail["reason"] = reason
        detail["deferred_reason"] = (
            reason
            if reason.startswith(
                ("SCOPE_QUANTITY_", "INSTANCE_QUANTITY_", "QUANTITY_", "GROUP_DEFERRED")
            )
            else None
        )
    if roll_plan_id is not None:
        detail["roll_plan_id"] = roll_plan_id
    return detail
