"""柜台归零统一撤销 ARMED 保护单（G-01-E3-C3）。

成交后快照与 60s 周期对账共用同一 flat sweep：按账号+合约（contract_key
归一）+方向把不在 active scope 的 ARMED 单置 CANCELLED；非终态换月计划/
换月行跳过，新单按 created_at 宽限。只改 DB，不调交易所撤单。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...common.contract_key import contract_key
from ..infrastructure.persistence.models import (
    ROLL_PLAN_TERMINAL_STATUSES,
    AuditLog,
    ProtectiveOrder,
    RollPlan,
)
from .protective_models import PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS
from .protective_quantity_markers import _protective_order_within_new_order_grace

# F-10-P1-C：柜台持仓归零统一 sweep（成交后快照 + 60s 周期对账共用）。
# scope = account_id + contract + position_direction；柜台累计持仓为 0 时把该
# scope 下所有 ARMED 保护单置 CANCELLED，只改 DB、不调交易所撤单。
AUDIT_PROTECTIVE_AUTO_CANCEL = "protective.auto_cancel"
AUTO_CANCEL_REASON_BROKER_FLAT_CONFIRMED = "BROKER_FLAT_CONFIRMED"
AUTO_CANCEL_SOURCE_FILL_SNAPSHOT = "FILL_SNAPSHOT"
AUTO_CANCEL_SOURCE_RECONCILE_SNAPSHOT = "RECONCILE_SNAPSHOT"
AUTO_CANCEL_SKIP_ROLL_IN_PROGRESS = "ROLL_IN_PROGRESS"
AUTO_CANCEL_SKIP_ROLL_ROW = "ROLL_ROW"


def _normalized_scopes(
    scopes: Iterable[tuple[str, str]] | None,
) -> list[tuple[str, str]] | None:
    """``(contract, direction)`` → ``(contract_key, direction)``；None 表示不过滤。"""
    if scopes is None:
        return None
    return [(contract_key(contract), str(direction)) for contract, direction in scopes]


def _scope_filter(items: list[tuple[str, str]]) -> Any:
    """按已归一化 scope 生成 SQL 过滤条件（与 ``contract_key`` 同语义）。"""
    return or_(
        *[
            and_(
                func.lower(func.trim(ProtectiveOrder.contract)) == contract,
                ProtectiveOrder.position_direction == direction,
            )
            for contract, direction in items
        ]
    )


async def _roll_skip_index(
    session: AsyncSession, account_id: int
) -> tuple[set[str], dict[tuple[str, str], str]]:
    """账号非终态换月计划索引：``(active_plan_ids, {(contract_key, direction): plan_id})``。

    flat sweep 与数量收敛共用同一换月边界，避免两处各写一份而产生偏差。
    """
    active_plan_ids: set[str] = set()
    roll_scopes: dict[tuple[str, str], str] = {}
    plans = (
        await session.execute(
            select(
                RollPlan.plan_id,
                RollPlan.old_contract,
                RollPlan.new_contract,
                RollPlan.direction,
            ).where(
                RollPlan.account_id == account_id,
                RollPlan.status.not_in(ROLL_PLAN_TERMINAL_STATUSES),
            )
        )
    ).all()
    for plan_id, old_contract, new_contract, direction in plans:
        active_plan_ids.add(str(plan_id))
        roll_scopes.setdefault(
            (contract_key(old_contract), str(direction)), str(plan_id)
        )
        roll_scopes.setdefault(
            (contract_key(new_contract), str(direction)), str(plan_id)
        )
    return active_plan_ids, roll_scopes


async def cancel_flat_armed_protectives(
    session: AsyncSession,
    *,
    account_id: int,
    active_scopes: Iterable[tuple[str, str]],
    source: str | None = None,
    now: datetime,
    snapshot_at: datetime | None = None,
    target_scopes: Iterable[tuple[str, str]] | None = None,
    reason: str = AUTO_CANCEL_REASON_BROKER_FLAT_CONFIRMED,
    min_age_seconds: float = PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS,
    skip_all_roll_rows: bool = False,
    write_audit: bool = True,
    audit_extra: Mapping[str, Any] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """柜台持仓归零后统一撤销该账号的 ARMED 保护单（调用方负责提交事务）。

    ``active_scopes`` = **成功**柜台持仓快照里累计数量 > 0 的
    ``(contract, position_direction)``。传入 active 而非 flat，是为了覆盖
    “快照返回空列表”的整账号 flat：列表为空时该账号所有 ARMED 保护单的
    scope 都不在 active 里，全部进入撤销候选。

    匹配条件（缺一不可）：``account_id`` + ``contract``（``contract_key`` 归一）
    + ``position_direction`` + ``status='ARMED'``。

    两个调用方共用本 helper（逻辑/事务/审计同一实现）：

    - 默认参数 = 柜台 flat 统一 sweep（F-10-P1-C）：``reason=BROKER_FLAT_CONFIRMED``、
      ``source`` 非空时审计写 ``source/snapshot_at``、30s 新单宽限、终态换月残留可清理。
    - 人工平仓完成（F-10-P1-A）传 ``target_scopes`` 限定 task scope、
      ``active_scopes=()``、``reason=MANUAL_CLOSE_FLAT``、``min_age_seconds=0``、
      ``skip_all_roll_rows=True``、``write_audit=False``（由 ``_finish`` 统一写
      AuditLog）、``audit_extra={"manual_close_task_id": ...}``、``source=None``
      （保持原审计 detail 精确契约，不新增 source/snapshot_at）。

    - INV-P1-1：禁止品种级/``symbol`` 级/“合约总持仓为 0”判据；异账号、异合约
      （含月份）、异方向、反方向持仓都不得命中；``target_scopes`` 进一步收窄。
    - INV-P1-3：只改 ``status``/``updated_at``，不写 ``error``（前端会按
      ``row.error`` 显示失败红标）、不调交易所撤单。
    - INV-P1-5：scope 命中非终态 ``RollPlan``（old/new 合约）或行
      ``roll_plan_id`` 仍属于非终态计划时跳过，避免换月保护单被撤；计划已
      终态或不存在的残留 ``roll_plan_id`` 不再永久保护，按 flat scope 撤销。
      ``skip_all_roll_rows=True``（人工路径）额外把任何非空 ``roll_plan_id``
      行视为跳过，保持 F-10-P1-A 原有边界。
    - 新单宽限：``created_at > now - min_age_seconds`` 的 ARMED 保持，下一轮
      sweep 再判断——成交后 CTP 持仓查询可能尚未反映新开仓，旧 flat 快照不得
      误撤 FillWriter 刚创建的保护单；``created_at`` 缺失时 fail-closed 不撤。
      人工路径传 ``0`` 保持立即撤销。
    - 覆盖人工、策略、保护单触发、外部终端等一切归零来源：不按
      ``instance_id``/``created_by`` 过滤。
    - 幂等：第二次 sweep 只看到剩余 ARMED 行，0 行时不写任何审计
      （INV-P1-4）；重复调用不会重复写审计。

    返回 ``{"cancelled": [...审计 detail...], "skipped": [...]}``；detail 供
    调用方直接写 ``AuditLog``（``write_audit=False`` 时）或作为任务汇总
    ``protective_auto_cancel_ids`` 来源。
    """
    account_id = int(account_id)
    active_keys = {
        (contract_key(contract), str(direction))
        for contract, direction in active_scopes
    }
    target_items = _normalized_scopes(target_scopes)
    if target_items is not None and not target_items:
        return {"cancelled": [], "skipped": []}
    stmt = select(ProtectiveOrder).where(
        ProtectiveOrder.account_id == account_id,
        ProtectiveOrder.status == "ARMED",
    )
    if target_items is not None:
        stmt = stmt.where(_scope_filter(target_items))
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
        return {"cancelled": [], "skipped": []}
    active_plan_ids, roll_scopes = await _roll_skip_index(session, account_id)

    cancelled: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    cutoff = now - timedelta(seconds=min_age_seconds)
    for row in rows:
        scope = (contract_key(row.contract), str(row.position_direction))
        if scope in active_keys:
            continue
        # 新单宽限：旧 flat 快照可能早于新开仓保护单创建；created_at 缺失
        # fail-closed。新单静默保持（下一轮再判断），不计 skipped，避免误报换月。
        if _protective_order_within_new_order_grace(row, cutoff):
            continue
        skip_reason = None
        roll_plan_id = None
        # 非终态计划 scope 优先整体跳过（人工路径保持这一优先级：存在换月计划
        # 时不再逐行报 ROLL_ROW）。终态/不存在计划的残留 roll_plan_id 不再永久
        # 保护；skip_all_roll_rows（人工）仍把任何非空 roll_plan_id 行跳过。
        if scope in roll_scopes:
            skip_reason = AUTO_CANCEL_SKIP_ROLL_IN_PROGRESS
            roll_plan_id = roll_scopes[scope]
        elif row.roll_plan_id is not None and (
            skip_all_roll_rows or str(row.roll_plan_id) in active_plan_ids
        ):
            skip_reason = AUTO_CANCEL_SKIP_ROLL_ROW
            roll_plan_id = str(row.roll_plan_id)
        if skip_reason is not None:
            skip_item: dict[str, Any] = {
                "protective_id": row.protective_id,
                "account_id": account_id,
                "contract": row.contract,
                "position_direction": row.position_direction,
                "reason": skip_reason,
                "roll_plan_id": roll_plan_id,
            }
            if source is not None:
                skip_item["source"] = source
            skipped.append(skip_item)
            continue
        row.status = "CANCELLED"
        row.updated_at = now
        detail: dict[str, Any] = {
            "protective_id": row.protective_id,
            "account_id": account_id,
            "contract": row.contract,
            "position_direction": row.position_direction,
            "instance_id": row.instance_id,
            "symbol": row.symbol,
            "oco_group": row.oco_group,
            "kind": row.kind,
            "quantity": format(Decimal(row.quantity).normalize(), "f"),
            "before_status": "ARMED",
            "after_status": "CANCELLED",
            "reason": reason,
            "roll_plan_id": row.roll_plan_id,
        }
        if source is not None:
            detail["source"] = source
            detail["snapshot_at"] = (
                snapshot_at.isoformat() if snapshot_at is not None else None
            )
        if audit_extra:
            detail.update(audit_extra)
        if write_audit:
            session.add(
                AuditLog(
                    action=AUDIT_PROTECTIVE_AUTO_CANCEL,
                    actor="trade_gateway",
                    detail=detail,
                )
            )
        cancelled.append(detail)
    if cancelled or skipped:
        await session.flush()
    return {"cancelled": cancelled, "skipped": skipped}
