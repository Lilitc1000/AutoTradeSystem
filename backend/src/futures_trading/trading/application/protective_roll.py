"""换月迁移保护单（G-01-E3-C4）。

``roll_executor`` 的受控内部入口：撤旧/恢复/按价差批量重建/查询计划内活动
保护单。不经 API 归属校验，但**不跳过** tick/数量有效性与审计；任一非法
整批回滚，绝不提交半组 OCO。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

from sqlalchemy import select

from ...common.errors import ValidationError
from ...common.types import ZERO
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import AuditLog, ProtectiveOrder
from .protective_models import (
    ACTIVE_STATUSES,
    _check_tick_alignment,
    _tick_size,
    _view,
)

# ---------------------------------------------------------------- 换月迁移（RC-G2）
#
# 以下三个入口是 ``roll_executor`` 的受控内部通道：不经过 API 归属校验，但也
# **不跳过** tick/数量有效性；它们只操作同一计划相关的保护单，且全部写审计。
# 手工/策略保护单的正常 CRUD 仍走 ``protective_order_service`` 的公开函数。

MIGRATED_REASON = "ROLL_PROTECTIVE_MIGRATED"


async def cancel_for_roll(
    protective_id: str, *, plan_id: str, reason: str = MIGRATED_REASON
) -> dict[str, Any]:
    """平旧前撤旧保护单（设计 §8）：只允许 ARMED → CANCELLED。

    返回最新视图；TRIGGERED/EXECUTING 原样返回，由执行器延后本轮移仓。
    """
    async with database.session() as session:
        row = (
            await session.execute(
                select(ProtectiveOrder).where(
                    ProtectiveOrder.protective_id == protective_id
                )
            )
        ).scalar_one_or_none()
        if row is None:
            raise KeyError(f"保护单 {protective_id} 不存在")
        if row.status == "ARMED":
            row.status = "CANCELLED"
            row.error = reason
            row.updated_at = datetime.now(UTC)
            session.add(
                AuditLog(
                    action="protective.cancel",
                    actor="roll",
                    detail={
                        "protective_id": protective_id,
                        "account_id": row.account_id,
                        "roll_plan_id": plan_id,
                        "reason": reason,
                    },
                )
            )
            await session.flush()
        return _view(row)


async def restore_for_roll(
    protective_id: str,
    *,
    plan_id: str,
    max_quantity: Decimal | None = None,
) -> dict[str, Any]:
    """保护单重建失败/平旧未清时恢复旧单（CANCELLED → ARMED）。

    ``max_quantity`` 用于按剩余平旧量截断，避免恢复出超过实际持仓的数量。
    """
    async with database.session() as session:
        row = (
            await session.execute(
                select(ProtectiveOrder).where(
                    ProtectiveOrder.protective_id == protective_id
                )
            )
        ).scalar_one_or_none()
        if row is None:
            raise KeyError(f"保护单 {protective_id} 不存在")
        if row.status == "CANCELLED" and str(row.error or "") == MIGRATED_REASON:
            row.status = "ARMED"
            row.error = None
            if max_quantity is not None and max_quantity > ZERO:
                row.quantity = min(Decimal(row.quantity), Decimal(max_quantity))
            row.updated_at = datetime.now(UTC)
            session.add(
                AuditLog(
                    action="protective.rearm",
                    actor="roll",
                    detail={
                        "protective_id": protective_id,
                        "account_id": row.account_id,
                        "roll_plan_id": plan_id,
                        "quantity": str(row.quantity),
                    },
                )
            )
            await session.flush()
        return _view(row)


async def create_roll_protectives(
    *,
    plan_id: str,
    items: list[dict[str, Any]],
    actor: str = "roll",
) -> list[ProtectiveOrder]:
    """按价差迁移结果批量创建新合约保护单（OCO 整组同事务）。

    调用方已用 ``RollPolicy.migrate_trigger_price`` 完成 tick 对齐与相对新均价
    的合法性校验；此处只做最后的最低限度校验（正数/tick 对齐），任一非法
    整批回滚，绝不提交半组 OCO。
    """
    if not items:
        return []
    async with database.session() as session:
        rows: list[ProtectiveOrder] = []
        for item in items:
            trigger_price = Decimal(item["trigger_price"])
            quantity = Decimal(item["quantity"])
            if trigger_price <= ZERO or quantity <= ZERO:
                raise ValidationError("换月保护单价格/数量必须为正")
            _check_tick_alignment(trigger_price, _tick_size(str(item["symbol"])))
            row = ProtectiveOrder(
                protective_id=f"po-{uuid4().hex[:12]}",
                owner_id=int(item["owner_id"]),
                account_id=int(item["account_id"]),
                instance_id=item.get("instance_id"),
                parent_order_id=None,
                contract=str(item["contract"]),
                symbol=str(item["symbol"]),
                position_direction=str(item["position_direction"]),
                kind=str(item["kind"]),
                trigger_price=trigger_price,
                trigger_when=str(item["trigger_when"]),
                quantity=quantity,
                trailing_mode="NONE",
                trail_distance=None,
                oco_group=item.get("oco_group"),
                status="ARMED",
                created_by="roll",
                roll_plan_id=plan_id,
                roll_source_protective_id=item.get("protective_id"),
            )
            session.add(row)
            rows.append(row)
        await session.flush()
        session.add(
            AuditLog(
                action="roll.protective_rebuilt",
                actor=actor,
                detail={
                    "plan_id": plan_id,
                    "account_id": rows[0].account_id if rows else None,
                    "protective_ids": [row.protective_id for row in rows],
                },
            )
        )
        return rows


async def list_roll_protectives(plan_id: str) -> list[ProtectiveOrder]:
    """该计划已创建且仍活动的保护单（重启防重复重建）。"""
    async with database.session() as session:
        rows = (
            await session.execute(
                select(ProtectiveOrder).where(
                    ProtectiveOrder.roll_plan_id == plan_id,
                    ProtectiveOrder.status.in_(ACTIVE_STATUSES),
                )
            )
        ).scalars()
        return list(rows)
