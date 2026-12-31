"""保护单触发状态机。

trade_gateway 触发的原子抢占 ARMED→TRIGGERED、部分成交 rearm、结果落库与
触发前无持仓撤销。状态变更与 audit_log 同事务；非法状态/来源仍失败关闭，
不调交易所撤单。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select, update

from ....common.errors import ValidationError
from ...infrastructure.persistence.database import database
from ...infrastructure.persistence.models import AuditLog, ProtectiveOrder
from .query import _get

# 触发前确认无持仓（trade_gateway._check_protectives）：不再 claim→execute→
# REJECTED，而是把当前 ARMED 行直接 CANCELLED；只动当前行，不写 error。
PROTECTIVE_CANCEL_NO_POSITION_REASON = "NO_POSITION_BEFORE_TRIGGER"


async def claim_triggered(
    protective_id: int,
    *,
    actor: str = "trade_gateway",
    quote_source: str | None = None,
    quote_ts: datetime | None = None,
    reduce_only: bool = False,
) -> bool:
    """原子抢占 ARMED→TRIGGERED；返回是否由当前 worker 抢到。

    F-07：自动状态变更必须落 audit_log（触发 + OCO 兄弟撤销），
    与状态写入同一事务，审计失败则整体回滚。

    CTP-D（设计 §8.3）：触发成功同时写 ``trigger_quote_source``/
    ``trigger_quote_ts``（来源证据）；调用方必须在「来源 + TD 健康」都已
    确认后才 claim，禁止先 claim 再等行情。
    """
    if quote_source not in (None, "ctp", "tq_fallback"):
        raise ValidationError(f"非法保护单触发行情来源：{quote_source}")
    async with database.session() as session:
        row = await _get(session, protective_id, 0, True)
        if row.status != "ARMED":
            return False
        row.status = "TRIGGERED"
        row.triggered_at = datetime.now(UTC)
        row.trigger_quote_source = quote_source
        row.trigger_quote_ts = quote_ts
        row.updated_at = datetime.now(UTC)
        cancelled_siblings: list[str] = []
        if row.oco_group:
            siblings = (
                (
                    await session.execute(
                        select(ProtectiveOrder).where(
                            ProtectiveOrder.oco_group == row.oco_group,
                            ProtectiveOrder.id != row.id,
                            ProtectiveOrder.status == "ARMED",
                        )
                    )
                )
                .scalars()
                .all()
            )
            for sibling in siblings:
                sibling.status = "CANCELLED"
                sibling.updated_at = datetime.now(UTC)
                cancelled_siblings.append(sibling.protective_id)
                session.add(
                    AuditLog(
                        action="protective.oco.cancel",
                        actor=actor,
                        detail={
                            "protective_id": sibling.protective_id,
                            "account_id": sibling.account_id,
                            "oco_group": row.oco_group,
                            "triggered_protective_id": row.protective_id,
                            "before_status": "ARMED",
                            "after_status": "CANCELLED",
                        },
                    )
                )
        session.add(
            AuditLog(
                action="protective.trigger",
                actor=actor,
                detail={
                    "protective_id": row.protective_id,
                    "account_id": row.account_id,
                    "oco_group": row.oco_group,
                    "before_status": "ARMED",
                    "after_status": "TRIGGERED",
                    "oco_cancelled": cancelled_siblings,
                    "quote_source": quote_source,
                    "quote_ts": quote_ts.isoformat() if quote_ts is not None else None,
                    "reduce_only": reduce_only,
                },
            )
        )
        await session.flush()
        return True


async def rearm_protective(
    protective_id: int,
    *,
    quantity: Decimal,
    error: str | None = None,
    actor: str = "trade_gateway",
) -> None:
    """部分成交后把剩余量重新武装（保留剩余仓位保护）。

    只在保护单仍处于触发执行链路（TRIGGERED/EXECUTING）时生效；若已被
    其它 worker 置为终态则不覆盖。F-07：实际 rearm 写 audit_log。
    """
    if quantity <= 0:
        return
    async with database.session() as session:
        row = await _get(session, protective_id, 0, True)
        if row.status not in {"TRIGGERED", "EXECUTING"}:
            return
        before = row.status
        row.status = "ARMED"
        row.quantity = quantity
        row.error = error
        # 回 ARMED 后旧的触发行情证据必须清空：否则状态快照会把上一轮
        # tq_fallback/ctp 来源与时间误当成当前触发依据（review P1）。
        row.trigger_quote_source = None
        row.trigger_quote_ts = None
        row.updated_at = datetime.now(UTC)
        session.add(
            AuditLog(
                action="protective.rearm",
                actor=actor,
                detail={
                    "protective_id": row.protective_id,
                    "account_id": row.account_id,
                    "before_status": before,
                    "after_status": "ARMED",
                    "quantity": str(quantity),
                    "error": error,
                },
            )
        )
        await session.flush()


async def mark_triggered_result(
    protective_id: int,
    *,
    status: str,
    order_id: str | None = None,
    error: str | None = None,
    actor: str = "trade_gateway",
) -> None:
    """记录保护单执行结果。

    ``order_id`` 是真实 ``orders.order_id``（首个成交/已提交订单），不是
    ``signal_id``；历史调用方传入的 signal 值不再由本模块生成。
    """
    if status not in {"EXECUTING", "FILLED", "REJECTED", "CANCELLED"}:
        raise ValidationError(f"非法保护单结果状态：{status}")
    async with database.session() as session:
        row = await _get(session, protective_id, 0, True)
        before = row.status
        row.status = status
        row.executed_order_id = order_id or row.executed_order_id
        row.error = error
        row.updated_at = datetime.now(UTC)
        # F-07：FILLED/REJECTED/EXECUTING 等自动结果变更写审计；重复写同状态
        # 不重复审计（幂等）。
        if before != status:
            session.add(
                AuditLog(
                    action="protective.result",
                    actor=actor,
                    detail={
                        "protective_id": row.protective_id,
                        "account_id": row.account_id,
                        "before_status": before,
                        "after_status": status,
                        "executed_order_id": row.executed_order_id,
                        "error": error,
                    },
                )
            )
        await session.flush()


async def cancel_armed_protective_without_position(
    protective_id: int,
    *,
    reason: str = PROTECTIVE_CANCEL_NO_POSITION_REASON,
    actor: str = "trade_gateway",
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """触发前确认无持仓：把当前 ARMED 保护单直接取消（幂等、不写 error）。

    只按 ``protective_id`` + ``status='ARMED'`` 条件更新当前行，不按账号/
    合约批量撤销（策略行持仓是实例级的，不能套用账号 flat sweep）；行状态
    已被并发改变时返回 ``None``，不重复审计、不抛错。

    写 ``protective.result`` 审计（``before_status=ARMED``、
    ``after_status=CANCELLED``、``reason=NO_POSITION_BEFORE_TRIGGER``）；
    不写 ``error``（避免前端失败红标）、不调交易所撤单。
    """
    moment = now or datetime.now(UTC)
    async with database.session() as session:
        row = (
            await session.execute(
                update(ProtectiveOrder)
                .where(
                    ProtectiveOrder.id == protective_id,
                    ProtectiveOrder.status == "ARMED",
                )
                .values(status="CANCELLED", updated_at=moment)
                .returning(
                    ProtectiveOrder.protective_id,
                    ProtectiveOrder.account_id,
                    ProtectiveOrder.contract,
                    ProtectiveOrder.position_direction,
                    ProtectiveOrder.instance_id,
                    ProtectiveOrder.symbol,
                    ProtectiveOrder.oco_group,
                    ProtectiveOrder.kind,
                    ProtectiveOrder.quantity,
                    ProtectiveOrder.roll_plan_id,
                )
            )
        ).first()
        if row is None:
            return None
        detail: dict[str, Any] = {
            "protective_id": row.protective_id,
            "account_id": row.account_id,
            "contract": row.contract,
            "position_direction": row.position_direction,
            "instance_id": row.instance_id,
            "symbol": row.symbol,
            "oco_group": row.oco_group,
            "kind": row.kind,
            "quantity": format(Decimal(row.quantity).normalize(), "f"),
            "roll_plan_id": row.roll_plan_id,
            "before_status": "ARMED",
            "after_status": "CANCELLED",
            "reason": reason,
        }
        session.add(AuditLog(action="protective.result", actor=actor, detail=detail))
        return detail
