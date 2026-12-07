"""保护单人工改价/撤单/OCO 组改价（G-01-E3-C2）。

人工 API 的写路径：单腿撤单/改价与 OCO 组同事务改价。策略维护单仍 409
只读；OCO 任一腿非 ARMED 或含旧 trailing 腿整体回滚，不做部分更新。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from ...common.errors import ValidationError
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import AuditLog, ProtectiveOrder
from .protective_models import (
    KINDS,
    ProtectiveError,
    _ensure_not_strategy_managed,
    _normalize_contract,
    _trigger_when,
    _validate,
    _view,
)
from .protective_query import _get, _require_position_and_price


async def cancel_protective_order(
    protective_id: int, *, owner_id: int, is_admin: bool = False, actor: str = "system"
) -> dict[str, Any]:
    async with database.session() as session:
        row = await _get(session, protective_id, owner_id, is_admin)
        if row.status != "ARMED":
            raise ValidationError(f"保护单状态 {row.status} 不能撤销")
        row.status = "CANCELLED"
        row.updated_at = datetime.now(UTC)
        session.add(
            AuditLog(
                action="protective.cancel",
                actor=actor,
                detail={"protective_id": row.protective_id, "account_id": row.account_id},
            )
        )
        await session.flush()
        return _view(row)


async def update_protective_order(
    protective_id: int,
    *,
    owner_id: int,
    is_admin: bool = False,
    trigger_price: Decimal | None = None,
    quantity: Decimal | None = None,
    trailing_mode: str | None = None,
    trail_distance: Decimal | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    async with database.session() as session:
        row = await _get(session, protective_id, owner_id, is_admin)
        # W12-B1-C08：策略维护单只读（人工 API 锁死）；策略侧改走专用内部函数。
        _ensure_not_strategy_managed(
            [row],
            protective_id=row.protective_id,
        )
        # W12-B1-C08：旧 trailing 行保留可读/可撤，但不再提供编辑能力；
        # 不迁移、不级联修改。
        if row.trailing_mode != "NONE":
            raise ProtectiveError(
                409,
                "TRAILING_LEGACY_READONLY",
                "该保护单使用已下线的移动止损，只可查看或撤销，不能再修改",
                protective_id=row.protective_id,
            )
        if row.status != "ARMED":
            raise ProtectiveError(
                409,
                "PROTECTIVE_NOT_ARMED",
                f"保护单状态 {row.status} 不能修改（仅 ARMED 可编辑）",
                protective_id=row.protective_id,
                status=row.status,
            )
        if trailing_mode not in (None, "NONE") or trail_distance is not None:
            raise ProtectiveError(
                422,
                "TRAILING_DEPRECATED",
                "移动止损已下线，请改为手动更新止损价",
                protective_id=row.protective_id,
            )
        next_price = row.trigger_price if trigger_price is None else trigger_price
        next_qty = row.quantity if quantity is None else quantity
        _validate(
            position_direction=row.position_direction,
            kind=row.kind,
            trigger_price=next_price,
            quantity=next_qty,
            trailing_mode=row.trailing_mode,
            trail_distance=row.trail_distance,
        )
        if trigger_price is not None:
            await _require_position_and_price(
                session,
                account_id=row.account_id,
                contract=_normalize_contract(row.contract),
                symbol=row.symbol or "".join(
                    ch for ch in row.contract if not ch.isdigit()
                ),
                position_direction=row.position_direction,
                kind=row.kind,
                trigger_price=trigger_price,
            )
        row.trigger_price = next_price
        row.quantity = next_qty
        row.trigger_when = _trigger_when(row.position_direction, row.kind)
        row.updated_at = datetime.now(UTC)
        session.add(
            AuditLog(
                action="protective.update",
                actor=actor,
                detail={
                    "protective_id": row.protective_id,
                    "account_id": row.account_id,
                    "trigger_price": str(next_price),
                    "quantity": str(next_qty),
                },
            )
        )
        await session.flush()
        return _view(row)


async def update_oco_group(
    oco_group: str,
    *,
    owner_id: int,
    is_admin: bool = False,
    stop_loss_price: Decimal | None = None,
    take_profit_price: Decimal | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    """OCO 组改价（W12-B1-C09）：同一事务更新组内全部 ARMED 腿。

    任一腿由策略维护（``instance_id`` 非空）、任一腿非 ARMED、或组内存在
    旧 trailing 只读腿 → 409，整体回滚（含策略维护锁，不允许“改手工腿、
    跳过策略腿”的部分更新）；组不存在/越权 → 404（不泄露存在性）；
    价格校验同 C07/C08。
    """
    if stop_loss_price is None and take_profit_price is None:
        raise ProtectiveError(
            422, "OCO_NO_CHANGE", "至少提供止损价或止盈价并产生实际变化"
        )
    requested: dict[str, Decimal] = {}
    if stop_loss_price is not None:
        requested["STOP_LOSS"] = stop_loss_price
    if take_profit_price is not None:
        requested["TAKE_PROFIT"] = take_profit_price
    group = str(oco_group).strip()
    if not group:
        # 契约 §8.1.1：本批新增端点统一 {code,message,context} 错误体。
        raise ProtectiveError(404, "OCO_NOT_FOUND", "OCO 组不存在", oco_group="")
    async with database.session() as session:
        rows = list(
            (
                await session.execute(
                    select(ProtectiveOrder)
                    .where(
                        ProtectiveOrder.oco_group == group,
                        ProtectiveOrder.kind.in_(KINDS),
                    )
                    .order_by(ProtectiveOrder.id)
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            raise ProtectiveError(
                404, "OCO_NOT_FOUND", "OCO 组不存在", oco_group=group
            )
        if not is_admin and any(int(row.owner_id) != int(owner_id) for row in rows):
            # 越权与不存在同码，不泄露他人 OCO 组存在性（§8.1.2）。
            raise ProtectiveError(
                404, "OCO_NOT_FOUND", "OCO 组不存在", oco_group=group
            )
        # W12-B1-C09：混合组（任一脚为策略维护）整组拒绝，避免只改手工腿
        # 造成 OCO 两腿价格由不同来源维护；策略侧只允许更新单腿。
        _ensure_not_strategy_managed(
            rows,
            oco_group=group,
        )
        non_armed = [row for row in rows if row.status != "ARMED"]
        if non_armed:
            raise ProtectiveError(
                409,
                "OCO_NOT_EDITABLE",
                "OCO 组内存在已触发/已撤销的腿，整组不可编辑",
                oco_group=group,
                statuses=sorted({row.status for row in non_armed}),
            )
        legacy = [row for row in rows if row.trailing_mode != "NONE"]
        if legacy:
            raise ProtectiveError(
                409,
                "TRAILING_LEGACY_READONLY",
                "OCO 组包含已下线的移动止损腿，只可查看或撤销，不能再修改",
                oco_group=group,
            )
        for kind, price in requested.items():
            if not any(row.kind == kind for row in rows):
                raise ProtectiveError(
                    422,
                    "OCO_LEG_MISSING",
                    f"OCO 组 {group} 没有 {kind} 腿，无法更新该价格",
                    oco_group=group,
                    kind=kind,
                )
            if price <= 0:
                raise ProtectiveError(
                    422, "OCO_NO_CHANGE", "触发价必须为正", oco_group=group, kind=kind
                )
        # 先完成全部校验，再统一写；任何一条失败都整体回滚。
        unchanged = all(
            all(
                row.trigger_price == price
                for row in rows
                if row.kind == kind
            )
            for kind, price in requested.items()
        )
        if unchanged:
            raise ProtectiveError(
                422,
                "OCO_NO_CHANGE",
                "止损价/止盈价与当前值相同，未产生变化",
                oco_group=group,
            )
        for kind, price in requested.items():
            for row in rows:
                if row.kind != kind:
                    continue
                await _require_position_and_price(
                    session,
                    account_id=row.account_id,
                    contract=_normalize_contract(row.contract),
                    symbol=row.symbol or "".join(
                        ch for ch in row.contract if not ch.isdigit()
                    ),
                    position_direction=row.position_direction,
                    kind=row.kind,
                    trigger_price=price,
                )
        updated: list[dict[str, Any]] = []
        now = datetime.now(UTC)
        for kind, price in requested.items():
            for row in rows:
                if row.kind != kind:
                    continue
                row.trigger_price = price
                row.trigger_when = _trigger_when(row.position_direction, row.kind)
                row.updated_at = now
                updated.append(_view(row))
        session.add(
            AuditLog(
                action="protective.oco.update",
                actor=actor,
                detail={
                    "oco_group": group,
                    "protective_ids": [row.protective_id for row in rows],
                    "changes": {kind: str(price) for kind, price in requested.items()},
                },
            )
        )
        await session.flush()
        return {
            "oco_group": group,
            "updated": updated,
            "legs": [_view(row) for row in rows],
        }
