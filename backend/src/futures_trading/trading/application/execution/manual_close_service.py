"""F-10 人工平仓任务服务（F10-A）：创建/查询/取消 + 重复提交保护。

本模块是**契约与持久化层**，不报单、不撤单、不实现执行器：

- 创建任务落 ``manual_close_tasks/legs`` 后立即返回，快照/对账不可用时仍
  创建 ``PENDING/UNPLANNED``（INV-F10-01/03/04/06/10/14/16）；
- 重复提交三道闸只做前两道（``client_request_id`` 幂等、活跃任务/在途减仓
  委托拦截），第三道出口幂等在 F10-B 执行器实现；
- 查询/取消仅供内部诊断/运维，不接入用户 UI；取消不自动撤单；
- 任务状态迁移、attempt、租约、成交汇总均由 F10-B 的 runner 在
  ``trade_gateway`` 内推进，本模块不提供领取/执行入口。

审计 action 统一 ``manual_close.task.*``（设计 §11.1）。创建与审计必须同
事务：审计写失败整体回滚，任务不得进入可报单状态。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from uuid import uuid4

from sqlalchemy import ColumnElement, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from futures_trading.common.instrument import SHFE_LIKE_EXCHANGES
from futures_trading.common.order_contract import Direction, Offset, PriceType

from ....common.instrument_registry import get_instrument
from ....common.settings import settings
from ....common.types import ZERO
from ...domain.model.order import OrderStatus
from ...infrastructure.persistence.database import database
from ...infrastructure.persistence.models import (
    MANUAL_CLOSE_ACTIVE_TASK_STATUSES,
    MANUAL_CLOSE_TASK_STATUSES,
    AuditLog,
    ManualCloseAttempt,
    ManualCloseLeg,
    ManualCloseTask,
    Order,
)
from ..account import AccountService
from .broker_position_snapshot import (
    SNAPSHOT_OK,
    BrokerPositionSnapshot,
    read_broker_positions,
)
from .projections import closeable_quantity, split_close_plans

logger = logging.getLogger(__name__)

# 任务状态（与 models 常量同义；单独导出便于服务/测试引用）。
TASK_PENDING = "PENDING"
TASK_RUNNING = "RUNNING"
TASK_RETRY_WAIT = "RETRY_WAIT"
TASK_MANUAL_REQUIRED = "MANUAL_REQUIRED"
TASK_COMPLETED = "COMPLETED"
TASK_CANCELLED = "CANCELLED"
TERMINAL_TASK_STATUSES = (TASK_MANUAL_REQUIRED, TASK_COMPLETED, TASK_CANCELLED)
ACTIVE_TASK_STATUSES = MANUAL_CLOSE_ACTIVE_TASK_STATUSES

PLAN_UNPLANNED = "UNPLANNED"
PLAN_PLANNED = "PLANNED"

LEG_ACTIVE_STATUSES = (
    "PLANNED",
    "READY",
    "SUBMITTING",
    "ACTIVE",
    "PARTIAL",
    "RETRY_WAIT",
)

CLOSE_OFFSETS = (Offset.CLOSE.value, Offset.CLOSE_TODAY.value, Offset.CLOSE_YESTERDAY.value)
# 非终态订单 = 在途减仓委托。PARTIAL 仍有剩余，必须拦截重复平仓。
INFLIGHT_ORDER_STATUSES = (
    OrderStatus.PENDING.value,
    OrderStatus.SUBMITTED.value,
    OrderStatus.PARTIAL.value,
)

# 稳定错误码（路由 detail.code；前端只按 code 决定 toast 文案，不解析 message）。
ERR_NO_ACTIVE_ACCOUNT = "CLOSE_NO_ACTIVE_ACCOUNT"
ERR_TASK_ACTIVE = "CLOSE_TASK_ACTIVE"
ERR_IN_FLIGHT = "CLOSE_IN_FLIGHT"
ERR_NOT_AVAILABLE = "CLOSE_NOT_AVAILABLE"
ERR_INSUFFICIENT = "CLOSE_INSUFFICIENT"
ERR_NOT_FOUND = "CLOSE_TASK_NOT_FOUND"
ERR_UNKNOWN_CONTRACT = "CLOSE_UNKNOWN_CONTRACT"
ERR_INVALID_REQUEST = "CLOSE_INVALID_REQUEST"
ERR_TASK_UNAVAILABLE = "CLOSE_TASK_UNAVAILABLE"
ERR_SNAPSHOT_UNAVAILABLE = "SNAPSHOT_UNAVAILABLE"

MAX_LIST_LIMIT = 100
RECENT_ATTEMPTS = 10


class ManualCloseError(Exception):
    """任务服务业务错误（带 HTTP 状态码与稳定错误码）。"""

    def __init__(self, status_code: int, code: str, message: str, **context: Any) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.context = context


@dataclass(frozen=True)
class CreateCloseTaskRequest:
    """创建任务入参（路由 Pydantic 模型已做基础校验）。"""

    contract: str
    direction: str
    offset: str
    quantity: int
    price_type: str
    limit_price: Decimal | None = None
    client_request_id: str | None = None


def _fmt(value: Decimal | None) -> str | None:
    """数量/价格统一字符串（保留 4 位小数的有效位，不用科学计数法）。"""
    if value is None:
        return None
    return format(value.normalize(), "f")


def _fmt_dt(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def leg_signal_id(task_id: str, leg_no: int) -> str:
    """leg 信号键（设计 §4.1）：长度 ≤32，满足 ``orders.signal_id``。"""
    return f"f10-{task_id[:8]}-L{leg_no}"


def _position_direction(close_direction: str) -> str:
    return "SHORT" if str(close_direction).upper() == "LONG" else "LONG"


def _visible(task: ManualCloseTask, owner_id: int | None, is_admin: bool) -> bool:
    """跨用户不可见（INV-F10-14）；管理员用于内部诊断。"""
    return is_admin or task.owner_id == owner_id


async def _find_by_client_request_id(client_request_id: str) -> ManualCloseTask | None:
    async with database.session() as session:
        return (
            await session.execute(
                select(ManualCloseTask).where(
                    ManualCloseTask.client_request_id == client_request_id
                )
            )
        ).scalar_one_or_none()


async def _find_active_task(
    *, account_id: int, contract: str, position_direction: str
) -> ManualCloseTask | None:
    async with database.session() as session:
        return (
            await session.execute(
                select(ManualCloseTask)
                .where(
                    ManualCloseTask.account_id == account_id,
                    ManualCloseTask.contract == contract,
                    ManualCloseTask.position_direction == position_direction,
                    ManualCloseTask.status.in_(ACTIVE_TASK_STATUSES),
                )
                .order_by(ManualCloseTask.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()


async def _inflight_close_order_ids(
    *, account_id: int, contract: str, close_direction: str
) -> list[str]:
    """在途减仓委托（§4.4 第 3 步）：只统计 CLOSE* 且非终态，开仓单不阻断。"""
    async with database.session() as session:
        rows = (
            await session.execute(
                select(Order.order_id)
                .where(
                    Order.account_id == account_id,
                    Order.contract == contract,
                    Order.direction == close_direction,
                    Order.offset.in_(CLOSE_OFFSETS),
                    Order.status.in_(INFLIGHT_ORDER_STATUSES),
                )
                .order_by(Order.id)
            )
        ).scalars()
        return [str(order_id) for order_id in rows]


async def _load_legs(session: AsyncSession, task_pk: int) -> list[ManualCloseLeg]:
    return list(
        (
            await session.execute(
                select(ManualCloseLeg)
                .where(ManualCloseLeg.task_id == task_pk)
                .order_by(ManualCloseLeg.leg_no)
            )
        ).scalars()
    )


async def _load_recent_attempts(
    session: AsyncSession, task_pk: int
) -> list[ManualCloseAttempt]:
    return list(
        (
            await session.execute(
                select(ManualCloseAttempt)
                .where(ManualCloseAttempt.task_id == task_pk)
                .order_by(ManualCloseAttempt.id.desc())
                .limit(RECENT_ATTEMPTS)
            )
        ).scalars()
    )


def _leg_view(leg: ManualCloseLeg, task_id: str) -> dict[str, Any]:
    return {
        "leg_no": leg.leg_no,
        "offset": leg.offset,
        "status": leg.status,
        "planned_quantity": _fmt(leg.planned_quantity),
        "filled_quantity": _fmt(leg.filled_quantity),
        "current_attempt_no": leg.current_attempt_no,
        "last_order_id": leg.last_order_id,
        # 尚未提交 attempt，last_signal_id 为空；按设计 §4.1 推导可读视图。
        "last_signal_id": leg.last_signal_id or leg_signal_id(task_id, leg.leg_no),
        "last_error_code": leg.last_error_code,
        "last_error": leg.last_error,
        "next_retry_at": _fmt_dt(leg.next_retry_at),
    }


def _attempt_view(attempt: ManualCloseAttempt) -> dict[str, Any]:
    return {
        "attempt_no": attempt.attempt_no,
        "status": attempt.status,
        "idempotency_key": attempt.idempotency_key,
        "signal_id": attempt.signal_id,
        "round_id": attempt.round_id,
        "order_id": attempt.order_id,
        "requested_quantity": _fmt(attempt.requested_quantity),
        "filled_quantity": _fmt(attempt.filled_quantity),
        "error_code": attempt.error_code,
        "error": attempt.error,
        "submitted_at": _fmt_dt(attempt.submitted_at),
        "resolved_at": _fmt_dt(attempt.resolved_at),
    }


def _result_view(task: ManualCloseTask) -> dict[str, Any] | None:
    """终态摘要（前端 toast 只消费 contract/remaining，不渲染任务详情）。"""
    if task.status not in TERMINAL_TASK_STATUSES:
        return None
    return {
        "contract": task.contract,
        "remaining": _fmt(task.result_remaining),
        "remaining_source": task.result_remaining_source,
        "terminal_status": task.status,
    }


def _task_view(
    task: ManualCloseTask,
    legs: list[ManualCloseLeg],
    attempts: list[ManualCloseAttempt],
    inflight_order_ids: list[str],
) -> dict[str, Any]:
    remaining = max(task.requested_quantity - task.total_filled, ZERO)
    return {
        "task_id": task.task_id,
        "status": task.status,
        "plan_state": task.plan_state,
        "account_id": task.account_id,
        "owner_id": task.owner_id,
        "actor": task.actor,
        "contract": task.contract,
        "symbol": task.symbol,
        "direction": task.close_direction,
        "position_direction": task.position_direction,
        "requested_offset": task.requested_offset,
        "requested_quantity": _fmt(task.requested_quantity),
        "price_type": task.price_type,
        "limit_price": _fmt(task.limit_price),
        "total_planned": _fmt(task.total_planned),
        "total_filled": _fmt(task.total_filled),
        "attempt_count": task.attempt_count,
        "retryable_failure_count": task.retryable_failure_count,
        "wait_round_count": task.wait_round_count,
        "next_retry_at": _fmt_dt(task.next_retry_at),
        "deadline_at": _fmt_dt(task.deadline_at),
        "last_error_code": task.last_error_code,
        "last_error": task.last_error,
        "broker_snapshot_checked_at": _fmt_dt(task.broker_snapshot_checked_at),
        "created_at": _fmt_dt(task.created_at),
        "updated_at": _fmt_dt(task.updated_at),
        "completed_at": _fmt_dt(task.completed_at),
        "cancelled_at": _fmt_dt(task.cancelled_at),
        "progress": {
            "requested": _fmt(task.requested_quantity),
            "planned": _fmt(task.total_planned),
            "filled": _fmt(task.total_filled),
            "remaining": _fmt(remaining),
        },
        "legs": [_leg_view(leg, task.task_id) for leg in legs],
        "attempts": [_attempt_view(attempt) for attempt in attempts],
        "inflight_order_ids": list(inflight_order_ids),
        "result": _result_view(task),
    }


def _summary_view(task: ManualCloseTask) -> dict[str, Any]:
    return {
        "task_id": task.task_id,
        "status": task.status,
        "plan_state": task.plan_state,
        "account_id": task.account_id,
        "contract": task.contract,
        "direction": task.close_direction,
        "position_direction": task.position_direction,
        "requested_quantity": _fmt(task.requested_quantity),
        "total_planned": _fmt(task.total_planned),
        "total_filled": _fmt(task.total_filled),
        "retryable_failure_count": task.retryable_failure_count,
        "next_retry_at": _fmt_dt(task.next_retry_at),
        "deadline_at": _fmt_dt(task.deadline_at),
        "last_error_code": task.last_error_code,
        "created_at": _fmt_dt(task.created_at),
        "result": _result_view(task),
    }


def _created_response(
    task: ManualCloseTask, legs: list[ManualCloseLeg]
) -> dict[str, Any]:
    """创建响应（202）：前端只用 task_id 做内存终态跟踪，不渲染 legs。"""
    return {
        "accepted": True,
        "task_id": task.task_id,
        "status": task.status,
        "plan_state": task.plan_state,
        "contract": task.contract,
        "legs": [
            {"offset": leg.offset, "planned_quantity": _fmt(leg.planned_quantity)}
            for leg in legs
        ],
        "note": "已受理，后台自动处理",
    }


async def _existing_idempotent_response(
    task: ManualCloseTask, *, owner_id: int | None
) -> dict[str, Any]:
    if task.owner_id != owner_id:
        # 不泄露他人任务存在性：按“处理中”拒绝，不返回 task_id。
        raise ManualCloseError(
            409,
            ERR_TASK_ACTIVE,
            f"{task.contract} 平仓处理中",
            contract=task.contract,
        )
    async with database.session() as session:
        legs = await _load_legs(session, task.id)
    return _created_response(task, legs)


def _plan_legs(
    *,
    snapshot: BrokerPositionSnapshot,
    contract: str,
    close_direction: str,
    position_direction: str,
    offset: Offset,
    quantity: int,
    is_shfe: bool,
) -> list[tuple[Offset, Decimal]]:
    """快照可用时生成 legs；不足/无持仓抛业务错误（不创建任务）。"""
    today, yesterday = closeable_quantity(snapshot.positions, contract, position_direction)
    total = today + yesterday
    if total <= ZERO:
        raise ManualCloseError(
            409,
            ERR_NOT_AVAILABLE,
            f"{contract} 平仓失败，剩余 0 手",
            contract=contract,
            remaining="0",
        )
    requested = Decimal(quantity)
    if offset == Offset.CLOSE:
        plans = split_close_plans(
            contract=contract,
            close_direction=close_direction,
            quantity=requested,
            positions=snapshot.positions,
            is_shfe=is_shfe,
        )
        if not plans:
            raise ManualCloseError(
                400,
                ERR_INSUFFICIENT,
                f"可平量不足：{contract} {position_direction} 柜台可平 {_fmt(total)} 手"
                f"（请求 {quantity}）",
                contract=contract,
                remaining=_fmt(total),
            )
        return plans
    # 显式桶优先（§5.2）：只生成对应桶单 leg，桶不足不擅自换桶。
    closeable = today if offset == Offset.CLOSE_TODAY else yesterday
    if requested > closeable:
        bucket = "今仓" if offset == Offset.CLOSE_TODAY else "昨仓"
        raise ManualCloseError(
            400,
            ERR_INSUFFICIENT,
            f"可平量不足：{contract} {position_direction} 柜台{bucket}可平 "
            f"{_fmt(closeable)} 手（请求 {quantity}）",
            contract=contract,
            remaining=_fmt(closeable),
        )
    return [(offset, requested)]


def _audit_create_detail(
    *,
    task: ManualCloseTask,
    legs: list[tuple[Offset, Decimal]],
    instrument_symbol: str,
    offset: Offset,
    snapshot: BrokerPositionSnapshot,
    wait_reason: str | None,
) -> dict[str, Any]:
    return {
        "task_id": task.task_id,
        "account_id": task.account_id,
        "owner_id": task.owner_id,
        "actor": task.actor,
        "contract": task.contract,
        "symbol": instrument_symbol,
        "direction": task.close_direction,
        "offset": offset.value,
        "position_direction": task.position_direction,
        "quantity": _fmt(task.requested_quantity),
        "price_type": task.price_type,
        "limit_price": _fmt(task.limit_price),
        "plan_state": task.plan_state,
        "legs": [
            {"leg_no": index, "offset": leg_offset.value, "planned_quantity": _fmt(qty)}
            for index, (leg_offset, qty) in enumerate(legs, start=1)
        ],
        "client_request_id": task.client_request_id,
        "position_source": "broker" if snapshot.state == SNAPSHOT_OK else "unavailable",
        "broker_snapshot_checked_at": _fmt_dt(snapshot.checked_at),
        "snapshot_state": snapshot.state,
        "wait_reason": wait_reason,
    }


async def create_close_task(
    *,
    owner_id: int | None,
    actor: str,
    request: CreateCloseTaskRequest,
) -> dict[str, Any]:
    """受理人工平仓任务并返回 202 视图；任何路径都**不产生报单**。"""
    if owner_id is None:
        raise ManualCloseError(409, ERR_NO_ACTIVE_ACCOUNT, "当前用户没有激活交易账号，请先在交易账号页激活")

    try:
        direction = Direction(request.direction)
        offset = Offset(request.offset)
        price_type = PriceType(request.price_type)
    except ValueError as exc:
        raise ManualCloseError(422, ERR_INVALID_REQUEST, "平仓参数非法") from exc
    if offset == Offset.OPEN:
        raise ManualCloseError(422, ERR_INVALID_REQUEST, "平仓任务只接受 CLOSE/CLOSE_TODAY/CLOSE_YESTERDAY")
    if price_type == PriceType.LIMIT and request.limit_price is None:
        raise ManualCloseError(400, ERR_INVALID_REQUEST, "限价单必须提供 limit_price")
    if price_type == PriceType.MARKET and request.limit_price is not None:
        raise ManualCloseError(400, ERR_INVALID_REQUEST, "市价单不带限价（由出口侧按对手价转换）")

    symbol = "".join(ch for ch in request.contract if not ch.isdigit())
    try:
        instrument = get_instrument(symbol)
    except Exception as exc:  # noqa: BLE001 - 注册表查不到 → 400
        raise ManualCloseError(
            400, ERR_UNKNOWN_CONTRACT, f"未知合约: {request.contract}（{exc}）"
        ) from exc

    position_direction = _position_direction(direction.value)
    account_id = await AccountService().get_active_id(owner_id=owner_id)
    if account_id is None:
        raise ManualCloseError(409, ERR_NO_ACTIVE_ACCOUNT, "当前用户没有激活交易账号，请先在交易账号页激活")

    client_request_id = request.client_request_id or None
    # 第 1 道闸：client_request_id 幂等（双击/网络重试返回同一 task_id）。
    if client_request_id is not None:
        existing = await _find_by_client_request_id(client_request_id)
        if existing is not None:
            return await _existing_idempotent_response(existing, owner_id=owner_id)

    # 第 2 道闸：活跃任务唯一（无 client_request_id 时的主要防线）。
    active = await _find_active_task(
        account_id=account_id,
        contract=request.contract,
        position_direction=position_direction,
    )
    if active is not None:
        raise ManualCloseError(
            409,
            ERR_TASK_ACTIVE,
            f"{request.contract} 平仓处理中",
            contract=request.contract,
        )

    # 第 3 道闸：在途减仓委托（本任务/其他终端/保护单）。
    inflight = await _inflight_close_order_ids(
        account_id=account_id,
        contract=request.contract,
        close_direction=direction.value,
    )
    if inflight:
        raise ManualCloseError(
            409,
            ERR_IN_FLIGHT,
            f"{request.contract} 平仓处理中",
            contract=request.contract,
            inflight_order_ids=inflight[:10],
        )

    now = datetime.now(UTC)
    deadline_at = now + timedelta(minutes=settings.manual_close_deadline_minutes)
    snapshot = await read_broker_positions(account_id)
    plans: list[tuple[Offset, Decimal]] = []
    wait_reason: str | None = None
    if snapshot.state == SNAPSHOT_OK:
        plans = _plan_legs(
            snapshot=snapshot,
            contract=request.contract,
            close_direction=direction.value,
            position_direction=position_direction,
            offset=offset,
            quantity=request.quantity,
            is_shfe=instrument.exchange in SHFE_LIKE_EXCHANGES,
        )
        plan_state = PLAN_PLANNED
    else:
        # INV-F10-01：快照/对账不可用不是错误，后台等待首次实时查询后再规划。
        plan_state = PLAN_UNPLANNED
        wait_reason = snapshot.detail or snapshot.state

    task = ManualCloseTask(
        task_id=uuid4().hex,
        client_request_id=client_request_id,
        account_id=account_id,
        owner_id=owner_id,
        actor=actor,
        contract=request.contract,
        symbol=instrument.symbol,
        close_direction=direction.value,
        position_direction=position_direction,
        requested_offset=offset.value,
        requested_quantity=Decimal(request.quantity),
        price_type=price_type.value,
        limit_price=request.limit_price,
        status=TASK_PENDING,
        plan_state=plan_state,
        total_planned=sum((qty for _offset, qty in plans), ZERO),
        total_filled=ZERO,
        attempt_count=0,
        retryable_failure_count=0,
        wait_round_count=0,
        deadline_at=deadline_at,
        broker_snapshot_checked_at=(
            snapshot.checked_at if snapshot.state == SNAPSHOT_OK else None
        ),
        last_error_code=ERR_SNAPSHOT_UNAVAILABLE if wait_reason else None,
        last_error=wait_reason,
        version=0,
        created_at=now,
        updated_at=now,
    )
    audit_detail = _audit_create_detail(
        task=task,
        legs=plans,
        instrument_symbol=instrument.symbol,
        offset=offset,
        snapshot=snapshot,
        wait_reason=wait_reason,
    )
    leg_rows: list[ManualCloseLeg] = []
    try:
        async with database.session() as session:
            session.add(task)
            await session.flush()
            for leg_no, (leg_offset, quantity) in enumerate(plans, start=1):
                leg = ManualCloseLeg(
                    task_id=task.id,
                    leg_no=leg_no,
                    offset=leg_offset.value,
                    planned_quantity=quantity,
                    filled_quantity=ZERO,
                    status="PLANNED",
                    current_attempt_no=0,
                )
                session.add(leg)
                leg_rows.append(leg)
            # 审计与任务同事务：审计写失败 → 整体回滚，任务不进入可报单状态。
            session.add(
                AuditLog(
                    action="manual_close.task.create",
                    actor=actor,
                    detail=audit_detail,
                )
            )
            await session.flush()
    except IntegrityError as exc:
        # 并发双击/活跃任务唯一索引冲突：确定性返回已有任务或“处理中”。
        if client_request_id is not None:
            existing = await _find_by_client_request_id(client_request_id)
            if existing is not None:
                return await _existing_idempotent_response(existing, owner_id=owner_id)
        raise ManualCloseError(
            409,
            ERR_TASK_ACTIVE,
            f"{request.contract} 平仓处理中",
            contract=request.contract,
        ) from exc
    except SQLAlchemyError as exc:
        logger.exception("创建人工平仓任务失败：account_id=%s contract=%s", account_id, request.contract)
        raise ManualCloseError(
            503, ERR_TASK_UNAVAILABLE, "平仓任务暂时不可用，请稍后重试"
        ) from exc

    return _created_response(task, leg_rows)


async def get_close_task(
    task_id: str, *, owner_id: int | None, is_admin: bool = False
) -> dict[str, Any]:
    """查询任务（内部/诊断）；跨用户/不存在统一 404，不泄露存在性。"""
    async with database.session() as session:
        task = (
            await session.execute(
                select(ManualCloseTask).where(ManualCloseTask.task_id == task_id)
            )
        ).scalar_one_or_none()
        if task is None or not _visible(task, owner_id, is_admin):
            raise ManualCloseError(404, ERR_NOT_FOUND, "平仓任务不存在")
        legs = await _load_legs(session, task.id)
        attempts = await _load_recent_attempts(session, task.id)
    inflight = await _inflight_order_ids_for_task(task, legs)
    return _task_view(task, legs, attempts, inflight)


async def list_close_tasks(
    *,
    owner_id: int | None,
    is_admin: bool = False,
    status: str = "active",
    limit: int = MAX_LIST_LIMIT,
) -> dict[str, Any]:
    """任务列表（内部诊断/测试）；用户 UI 不轮询。"""
    condition: ColumnElement[bool]
    if status == "active":
        condition = ManualCloseTask.status.in_(ACTIVE_TASK_STATUSES)
    elif status in MANUAL_CLOSE_TASK_STATUSES:
        condition = ManualCloseTask.status == status
    else:
        raise ManualCloseError(422, ERR_INVALID_REQUEST, f"未知任务状态: {status}")
    stmt = select(ManualCloseTask).where(condition)
    if not is_admin:
        stmt = stmt.where(ManualCloseTask.owner_id == owner_id)
    stmt = stmt.order_by(ManualCloseTask.id.desc()).limit(min(max(limit, 1), MAX_LIST_LIMIT))
    async with database.session() as session:
        tasks = list((await session.execute(stmt)).scalars())
    return {"close_tasks": [_summary_view(task) for task in tasks]}


async def cancel_close_task(
    task_id: str, *, actor: str, owner_id: int | None, is_admin: bool = False
) -> dict[str, Any]:
    """取消任务（内部/运维）；幂等，已终态返回当前状态；**不自动撤单**。"""
    async with database.session() as session:
        task = (
            await session.execute(
                select(ManualCloseTask).where(ManualCloseTask.task_id == task_id)
            )
        ).scalar_one_or_none()
        if task is None or not _visible(task, owner_id, is_admin):
            raise ManualCloseError(404, ERR_NOT_FOUND, "平仓任务不存在")
        if task.status in TERMINAL_TASK_STATUSES:
            return {
                "task_id": task.task_id,
                "status": task.status,
                "cancelled": False,
            }
        now = datetime.now(UTC)
        # 条件更新：执行器（F10-B）可能已把任务推进到终态，不能覆盖。
        result = await session.execute(
            update(ManualCloseTask)
            .where(
                ManualCloseTask.id == task.id,
                ManualCloseTask.status.in_(ACTIVE_TASK_STATUSES),
            )
            .values(
                status=TASK_CANCELLED,
                cancelled_at=now,
                updated_at=now,
                next_retry_at=None,
                lease_owner=None,
                lease_expires_at=None,
                version=ManualCloseTask.version + 1,
            )
        )
        if cast(CursorResult[Any], result).rowcount:
            await session.execute(
                update(ManualCloseLeg)
                .where(
                    ManualCloseLeg.task_id == task.id,
                    ManualCloseLeg.status.in_(LEG_ACTIVE_STATUSES),
                )
                .values(status="CANCELLED", next_retry_at=None, updated_at=now)
            )
            await session.flush()
            legs = await _load_legs(session, task.id)
            inflight = await _inflight_order_ids_for_task(task, legs)
            session.add(
                AuditLog(
                    action="manual_close.task.cancelled",
                    actor=actor,
                    detail={
                        "task_id": task.task_id,
                        "account_id": task.account_id,
                        "owner_id": task.owner_id,
                        "actor": actor,
                        "from_status": task.status,
                        "inflight_order_ids": inflight,
                        "auto_cancel_orders": False,
                    },
                )
            )
            await session.flush()
        await session.refresh(task)
        return {
            "task_id": task.task_id,
            "status": task.status,
            "cancelled": task.status == TASK_CANCELLED,
        }


async def _inflight_order_ids_for_task(
    task: ManualCloseTask, legs: list[ManualCloseLeg]
) -> list[str]:
    """本任务归属的非终态委托（按 signal_id 汇总，含执行器内部追价轮次）。"""
    signal_ids = [
        leg.last_signal_id or leg_signal_id(task.task_id, leg.leg_no) for leg in legs
    ]
    signal_ids = [signal_id for signal_id in signal_ids if signal_id]
    if not signal_ids:
        return []
    stmt = select(Order.order_id).where(
        Order.signal_id.in_(signal_ids),
        Order.status.in_(INFLIGHT_ORDER_STATUSES),
    )
    if task.account_id is not None:
        stmt = stmt.where(Order.account_id == task.account_id)
    async with database.session() as session:
        rows = (await session.execute(stmt.order_by(Order.id))).scalars()
        return [str(order_id) for order_id in rows]
