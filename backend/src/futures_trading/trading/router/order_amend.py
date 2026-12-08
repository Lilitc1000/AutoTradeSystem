"""手工单改单路由（G-01-E1-F）：撤单确认 + 重下剩余量。

从 ``trading.py`` 原样迁出 ``POST /orders/{order_id}/amend`` 及其专属
helper / 常量，保持 path/method/schema/tags/operationId 与 202 状态码不变。
改单两腿（CANCEL + replacement ORDER）永远写 outbox，由 dispatcher 投递；
DB 级单飞租约（``order_amend_intents`` 部分唯一索引）与 10s 撤单确认语义
均沿用原实现，不新增状态、不改错误码。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from ...common.order_dto import OrderCommand
from ...common.settings import settings
from ...common.types import ZERO, Price, Quantity
from ..application.account import AccountService
from ..application.execution.order_outbox import (
    CancelTargetUnavailableError,
    enqueue,
    enqueue_cancel,
)
from ..application.strategy_service import record_audit
from ..domain.model.order import Direction, Offset, PriceType
from ..infrastructure.messaging.bus_order_port import command_to_payload
from ..infrastructure.persistence.models import (
    AuditLog,
    Order,
    OrderAmendIntent,
)
from .auth import CurrentUser
from .trading_shared import _fmt, _is_admin, _session

router = APIRouter()
logger = logging.getLogger(__name__)

# W12-B1-C05：改单 = 撤单 + 重下剩余量。撤单确认必须在 10s 内从 PG
# 观察到 CANCELLED（来源是 trade_gateway 的 OnRtnOrder 投影/柜台快照兜底），
# 超时绝不重下——旧的撤单链路本来就不在内存里臆测终态。
ORDER_AMEND_CANCEL_CONFIRM_SECONDS = 10.0
ORDER_AMEND_POLL_INTERVAL_SECONDS = 0.2
# 改单只允许活动且未进入部分成交的状态（PARTIAL 需先撤单，见契约 §8.1.4）。
AMENDABLE_ORDER_STATUSES = frozenset({"PENDING", "SUBMITTED"})
# 单飞租约（DB 级）：覆盖 10s 撤单确认 + 重下/审计；进程崩溃后最多
# 60s 自动失效（由下一次抢占清理过期 ACTIVE 行），不会永久锁死订单。
ORDER_AMEND_LEASE_SECONDS = 60.0
AMEND_INTENT_ACTIVE = "ACTIVE"
AMEND_INTENT_EXPIRED = "EXPIRED"
AMEND_INTENT_REPLACED = "REPLACED"
AMEND_INTENT_REPLACE_FAILED = "REPLACE_FAILED"
AMEND_INTENT_CANCEL_NOT_CONFIRMED = "CANCEL_NOT_CONFIRMED"
AMEND_INTENT_TERMINAL = "TERMINAL"
AMEND_INTENT_FAILED = "FAILED"
# 撤单确认轮询中出现的终态：订单已不可能按撤单语义改单，返回 409 而非 504。
CANCEL_CONFIRM_TERMINAL_STATUSES = frozenset({"FILLED", "REJECTED"})


async def _claim_amend_intent(
    *, order_id: str, account_id: int, actor: str, new_signal_id: str
) -> int:
    """抢占改单单飞租约（DB 部分唯一索引，跨进程/多 worker 有效）。

    先条件 UPDATE 清理过期 ACTIVE 行（崩溃兜底），再 INSERT；并发冲突由
    ``uq_order_amend_intents_active`` 拒绝，返回 409 ``ORDER_AMEND_IN_PROGRESS``。
    抢占失败不产生任何副作用（不审计、不撤单、不重下）。
    """
    now = datetime.now(UTC)
    try:
        async with _session() as session:
            await session.execute(
                update(OrderAmendIntent)
                .where(
                    OrderAmendIntent.order_id == order_id,
                    OrderAmendIntent.status == AMEND_INTENT_ACTIVE,
                    OrderAmendIntent.expires_at < now,
                )
                .values(status=AMEND_INTENT_EXPIRED, updated_at=now)
            )
            intent = OrderAmendIntent(
                order_id=order_id,
                account_id=account_id,
                actor=actor,
                new_signal_id=new_signal_id,
                status=AMEND_INTENT_ACTIVE,
                created_at=now,
                updated_at=now,
                expires_at=now + timedelta(seconds=ORDER_AMEND_LEASE_SECONDS),
            )
            session.add(intent)
            await session.flush()
            return int(intent.id)
    except IntegrityError as exc:
        raise _amend_error(
            409,
            "ORDER_AMEND_IN_PROGRESS",
            "该订单已有改单请求正在处理，请刷新订单状态后重试",
            order_id=order_id,
        ) from exc


async def _release_amend_intent(intent_id: int, status: str) -> None:
    """把租约置终态（成功/504/502/异常统一出口调用）。

    释放失败只记日志、不覆盖业务结果：``expires_at`` 到期后下一次抢占会
    自动清理，最多阻塞一个租约周期；让释放异常改变已发生的撤单/重下事实
    反而会诱导用户重复操作。
    """
    try:
        async with _session() as session:
            await session.execute(
                update(OrderAmendIntent)
                .where(
                    OrderAmendIntent.id == intent_id,
                    OrderAmendIntent.status == AMEND_INTENT_ACTIVE,
                )
                .values(status=status, updated_at=datetime.now(UTC))
            )
    except Exception:  # noqa: BLE001 - 租约到期兜底，释放失败不得改变业务结果
        logger.exception("改单单飞租约释放失败：intent=%s status=%s", intent_id, status)


def _amend_error(
    status_code: int, code: str, message: str, **context: object
) -> HTTPException:
    """改单错误体（新增端点统一 code/message/context，契约 §8.1.1）。"""
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": message, "context": dict(context)},
    )


class AmendOrderIn(BaseModel):
    """改单请求：至少一项，且必须产生实际变化（契约 §8.1.4 W12-B1-C05）。

    ``quantity`` 是**目标总数量**（不是增量），必须大于已成交量；重下量由
    后端按 ``quantity - filled_quantity`` 计算。``limit_price`` 只允许
    修改 LIMIT 单的价格。
    """

    # 契约 §8.1.1：价格一律字符串传输；用 str 接收后自行解析，保证
    # 业务 422 走本批统一错误体（而不是 FastAPI 默认校验列表）。
    limit_price: str | None = Field(default=None, description="新限价字符串（仅 LIMIT 单）")
    quantity: int | None = Field(default=None, description="目标总数量（须大于已成交量）")
    reason: str | None = Field(default=None, max_length=200)


def _parse_amend_price(value: str | None) -> Decimal | None:
    """改单限价字符串 → Decimal；非法格式 422 ``AMEND_PRICE_INVALID``。"""
    if value is None:
        return None
    try:
        parsed = Decimal(value.strip())
    except ArithmeticError as exc:
        raise _amend_error(
            422, "AMEND_PRICE_INVALID", "限价格式非法", limit_price=value
        ) from exc
    if not parsed.is_finite():
        raise _amend_error(422, "AMEND_PRICE_INVALID", "限价格式非法", limit_price=value)
    return parsed


async def _resolve_amend_account(order: Order, user: CurrentUser) -> int:
    """解析改单目标账号并做归属校验（越权/不存在统一 404）。

    与撤单（C04）同语义：普通用户缺省用当前激活账号；无激活账号是
    **前置条件缺失**（409 ``NO_ACTIVE_ACCOUNT``），不是订单不存在，不得
    伪装成 404；订单不属于激活账号才是 404（不泄露他人订单存在性）。
    管理员可跨账号（用订单自身账号路由）。
    """
    if _is_admin(user):
        if order.account_id is None:
            raise _amend_error(
                409,
                "ORDER_NOT_AMENDABLE",
                f"订单 {order.order_id} 缺少交易账号，无法改单",
                order_id=order.order_id,
            )
        return int(order.account_id)
    active = (
        await AccountService().get_active_id(owner_id=user.id)
        if getattr(user, "id", None) is not None
        else None
    )
    if active is None:
        raise _amend_error(
            409,
            "NO_ACTIVE_ACCOUNT",
            "当前用户没有激活交易账号，请先激活后再改单",
            order_id=order.order_id,
        )
    if order.account_id is None or int(order.account_id) != int(active):
        raise _amend_error(
            404, "ORDER_NOT_FOUND", f"订单 {order.order_id} 不存在", order_id=order.order_id
        )
    return int(active)


async def _wait_for_cancel_confirmation(order_pk: int) -> str:
    """轮询 PG 直到撤单结果：``CANCELLED`` / ``FILLED`` / ``REJECTED`` / ``TIMEOUT``。

    只读取 trade_gateway 投影落库的 ``orders.status``（真实柜台回报），
    不做任何本地状态推测。``FILLED/REJECTED`` 必须原样返回：它们不是
    "撤单未确认"，而是订单已进入终态，调用方要返回 409 而不是 504。
    超时返回后调用方必须 504 且不得重下。
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + ORDER_AMEND_CANCEL_CONFIRM_SECONDS
    while True:
        async with _session() as session:
            status = (
                await session.execute(select(Order.status).where(Order.id == order_pk))
            ).scalar_one_or_none()
        normalized = str(status or "").upper()
        if normalized == "CANCELLED":
            return "CANCELLED"
        if normalized in CANCEL_CONFIRM_TERMINAL_STATUSES:
            return normalized
        remaining = deadline - loop.time()
        if remaining <= 0:
            return "TIMEOUT"
        await asyncio.sleep(min(ORDER_AMEND_POLL_INTERVAL_SECONDS, remaining))


async def _record_amend_result(detail: dict[str, Any]) -> None:
    """改单结果审计（尽力而为）。

    动作（撤单/重下）已经发生、无法回滚；结果审计失败不得改变返回给用户的
    真实状态，否则用户会重复操作——只记录错误日志，请求审计已在动作前落库。
    """
    try:
        await record_audit("order.amend.result", "api_dashboard", detail)
    except Exception:  # noqa: BLE001 - 审计失败不能掩盖已发生的撤单/重下事实
        logger.exception("改单结果审计失败：%s", detail.get("order_id"))


async def _amend_via_outbox(
    order: Order,
    user: CurrentUser,
    payload: AmendOrderIn,
    *,
    target_account: int,
    status: str,
    filled: Decimal,
    old_limit_price: Decimal | None,
    target_quantity: Decimal,
    new_limit_price: Decimal | None,
    new_signal_id: str,
    intent_id: int,
) -> dict[str, object]:
    """O4-A2/O4-D：改单的撤单腿/重下腿永远走 outbox（不 direct publish）。

    事务边界（设计页 §23.4/§30，INV-O1/O4A-1）：
    - ``order.amend.request`` 审计与 CANCEL outbox（``enqueue_cancel``，target=原订单）
      同一事务提交；提交后**不** direct ``publish_order_cancel``，由 dispatcher 投递。
    - 等待语义完全复用 ``_wait_for_cancel_confirmation``：只有 ``CANCELLED`` 继续；
      ``FILLED/REJECTED`` → 409、超时 → 504，两者都绝不写 replacement outbox。
    - 撤单确认后重读成交量并计算 remaining；``order.amend.result`` 审计与 replacement
      ORDER outbox（新 signal_id，``client_request_id=amend-<intent_id>`` 防同一 intent
      重复入队）同一事务提交；提交后**不** direct ``publish_order_command``。
    - 任一入队失败：事务回滚（不会出现“审计有、outbox 无”），返回 502。

    租约/状态机沿用 ``OrderAmendIntent``（ACTIVE → REPLACED/REPLACE_FAILED/
    CANCEL_NOT_CONFIRMED/TERMINAL/FAILED），不新增状态。
    """
    intent_status = AMEND_INTENT_FAILED
    try:
        request_detail: dict[str, Any] = {
            "order_id": order.order_id,
            "account_id": target_account,
            "contract": order.contract,
            "direction": order.direction,
            "offset": order.offset,
            "price_type": order.price_type,
            "before_status": status,
            "old_quantity": _fmt(Decimal(order.quantity)),
            "old_limit_price": _fmt(old_limit_price),
            "target_quantity": str(target_quantity),
            "new_limit_price": _fmt(new_limit_price),
            "filled_quantity": _fmt(filled),
            "order_ref": order.order_ref,
            "front_id": order.front_id,
            "session_id": order.session_id,
            "new_signal_id": new_signal_id,
            "reason": payload.reason,
            "result": "requested",
            "delivery": "outbox",
        }
        try:
            async with _session() as session:
                cancel_row, _ = await enqueue_cancel(
                    session,
                    outbox_id=str(uuid4()),
                    target_order_id=order.order_id,
                    account_id=target_account,
                    actor=user.username,
                    reason=payload.reason or "amend",
                )
                request_detail["outbox_id"] = cancel_row.outbox_id
                session.add(
                    AuditLog(
                        action="order.amend.request",
                        actor=user.username,
                        detail=request_detail,
                    )
                )
        except CancelTargetUnavailableError as exc:
            # 校验后订单已被撤/成交（并发窗口）：明确 409，不建行、不重下。
            intent_status = AMEND_INTENT_TERMINAL
            raise _amend_error(
                409,
                "ORDER_NOT_AMENDABLE",
                f"订单在改单前已不可撤：{exc}，未重新下单",
                order_id=order.order_id,
                before_status=status,
            ) from exc
        except Exception as exc:  # noqa: BLE001 - 入队失败必须 502，且审计随事务回滚
            logger.error(
                "改单撤单 outbox 入队失败 order_id=%s: %s", order.order_id, exc
            )
            raise _amend_error(
                502,
                "AMEND_CANCEL_OUTBOX_FAILED",
                "撤单指令入队失败，订单未变更，请稍后重试",
                order_id=order.order_id,
            ) from exc

        outcome = await _wait_for_cancel_confirmation(int(order.id))
        if outcome in CANCEL_CONFIRM_TERMINAL_STATUSES:
            intent_status = AMEND_INTENT_TERMINAL
            await _record_amend_result(
                {
                    "order_id": order.order_id,
                    "account_id": target_account,
                    "result": "order_terminal",
                    "outcome": outcome,
                    "new_signal_id": new_signal_id,
                    "cancel_outbox_id": cancel_row.outbox_id,
                }
            )
            raise _amend_error(
                409,
                "ORDER_NOT_AMENDABLE",
                f"订单在撤单确认过程中已进入终态 {outcome}，未重新下单",
                order_id=order.order_id,
                before_status=status,
                after_status=outcome,
            )
        if outcome != "CANCELLED":
            intent_status = AMEND_INTENT_CANCEL_NOT_CONFIRMED
            await _record_amend_result(
                {
                    "order_id": order.order_id,
                    "account_id": target_account,
                    "result": "cancel_not_confirmed",
                    "outcome": outcome,
                    "new_signal_id": new_signal_id,
                    "cancel_outbox_id": cancel_row.outbox_id,
                }
            )
            raise _amend_error(
                504,
                "CANCEL_NOT_CONFIRMED",
                (
                    f"撤单未在 {ORDER_AMEND_CANCEL_CONFIRM_SECONDS:.0f} 秒内确认，"
                    "原订单可能仍然有效；未重新下单，请刷新订单后重试"
                ),
                order_id=order.order_id,
                outcome=outcome,
            )

        # 撤单确认后重读最新成交量：撤单前可能发生部分成交，重下量以当前为准。
        async with _session() as session:
            confirmed = await session.get(Order, order.id)
        filled_now = (
            Decimal(confirmed.filled_quantity or ZERO) if confirmed is not None else filled
        )
        remaining = Decimal(format((target_quantity - filled_now).normalize(), "f"))
        if remaining <= ZERO:
            intent_status = AMEND_INTENT_REPLACE_FAILED
            await _record_amend_result(
                {
                    "order_id": order.order_id,
                    "account_id": target_account,
                    "result": "replace_skipped",
                    "filled_quantity": _fmt(filled_now),
                    "new_signal_id": new_signal_id,
                    "cancel_outbox_id": cancel_row.outbox_id,
                }
            )
            raise _amend_error(
                502,
                "REPLACE_FAILED",
                "原挂单已撤销，但目标总量已被成交覆盖，未重新下单，请手动核对",
                order_id=order.order_id,
                filled_quantity=_fmt(filled_now),
            )

        command = OrderCommand(
            instance_id="manual",
            contract=order.contract,
            symbol=order.symbol,
            direction=Direction(str(order.direction)),
            offset=Offset(str(order.offset)),
            quantity=Quantity(remaining),
            price_type=PriceType(str(order.price_type)),
            limit_price=Price(new_limit_price) if new_limit_price is not None else None,
            signal_id=new_signal_id,
            account_id=target_account,
            # 保留原单的保护单参数，避免改单丢失用户已设置的止损/止盈。
            stop_loss_price=(
                Price(order.stop_loss_price) if order.stop_loss_price is not None else None
            ),
            take_profit_price=(
                Price(order.take_profit_price) if order.take_profit_price is not None else None
            ),
            trailing_mode=str(order.trailing_mode or "NONE"),
            trail_distance=order.trail_distance,
        )
        replace_detail: dict[str, Any] = {
            "order_id": order.order_id,
            "account_id": target_account,
            "result": "replaced",
            "new_signal_id": new_signal_id,
            "remaining_quantity": _fmt(remaining),
            "target_quantity": str(target_quantity),
            "filled_quantity": _fmt(filled_now),
            "price_type": order.price_type,
            "new_limit_price": _fmt(new_limit_price),
            "delivery": "outbox",
        }
        try:
            now = datetime.now(UTC)
            async with _session() as session:
                replacement_row = await enqueue(
                    outbox_id=str(uuid4()),
                    source="MANUAL",
                    account_id=target_account,
                    instance_id="manual",
                    idempotency_key=command.idempotency_key,
                    contract=command.contract,
                    symbol=command.symbol,
                    direction=str(command.direction),
                    offset=str(command.offset),
                    quantity=command.quantity,
                    payload=command_to_payload(command),  # type: ignore[arg-type]
                    expires_at=now
                    + timedelta(seconds=settings.outbox_manual_ttl_seconds),
                    signal_id=new_signal_id,
                    # 同一 amend intent 重试/并发不得写出第二行 replacement；
                    # 504 后用户新 intent → 新 id，允许重新改单。
                    client_request_id=f"amend-{intent_id}",
                    now=now,
                    session=session,
                )
                replace_detail["outbox_id"] = replacement_row.outbox_id
                session.add(
                    AuditLog(
                        action="order.amend.result",
                        actor=user.username,
                        detail=replace_detail,
                    )
                )
        except Exception as exc:  # noqa: BLE001 - 旧单已撤，重下入队失败必须 502
            intent_status = AMEND_INTENT_REPLACE_FAILED
            await _record_amend_result(
                {
                    "order_id": order.order_id,
                    "account_id": target_account,
                    "result": "replace_failed",
                    "new_signal_id": new_signal_id,
                    "remaining_quantity": _fmt(remaining),
                    "error": str(exc),
                    "cancel_outbox_id": cancel_row.outbox_id,
                }
            )
            raise _amend_error(
                502,
                "REPLACE_FAILED",
                "原挂单已撤销，重新下单失败，请手动重新下单",
                order_id=order.order_id,
                new_signal_id=new_signal_id,
            ) from exc

        intent_status = AMEND_INTENT_REPLACED
        return {
            "accepted": True,
            "old_order_id": order.order_id,
            "cancel_status": "CANCELLED",
            "remaining_quantity": _fmt(remaining),
            "new_signal_id": new_signal_id,
            "price_type": order.price_type,
            "limit_price": _fmt(new_limit_price),
            "account_id": target_account,
            "queued": True,
            "cancel_outbox_ids": [cancel_row.outbox_id],
            "replace_outbox_ids": [replacement_row.outbox_id],
            "note": (
                "撤单已确认；剩余量已入队 trade.order（outbox 投递，新单尚未确认，"
                "请刷新订单列表核对）"
            ),
        }
    finally:
        await _release_amend_intent(intent_id, intent_status)


@router.post("/orders/{order_id}/amend", status_code=202)
async def amend_order(
    order_id: str, payload: AmendOrderIn, user: CurrentUser
) -> dict[str, object]:
    """手工单改价/改量（W12-B1-C05）：撤单 + 重下剩余量。

    硬约束（契约 §8.1.4 / §8.1.10）：

    - 仅 ``instance_id='manual'``（策略单返回 409）；
    - 仅 ``PENDING/SUBMITTED``（PARTIAL 及终态返回 409）；
    - 改价仅 LIMIT；``quantity`` 是目标总量且必须大于已成交量；
    - 数据库级单飞：同一订单同一时刻只允许一个 amend（``order_amend_intents``
      部分唯一索引），并发抢占失败返回 409 ``ORDER_AMEND_IN_PROGRESS``；
    - ``order.amend.request`` 审计与 CANCEL outbox 同事务提交（失败即不撤单）；
    - 10s 内轮询 PG 到 ``CANCELLED``，超时返回 504 且**绝不重下**；轮询中
      出现 ``FILLED/REJECTED`` 是终态，返回 409 ``ORDER_NOT_AMENDABLE``；
    - 重下使用新 ``signal_id``（不复用旧幂等键），失败返回 502。

    本接口不直连 CTP：撤单/重下的 outbox 行由 dispatcher 投递给 trade_gateway。
    O4-D 硬切后永远走 outbox：``order.amend.request`` + CANCEL outbox、
    ``order.amend.result`` + replacement ORDER outbox 分别同事务提交且不
    direct publish；响应含 ``queued/cancel_outbox_ids/replace_outbox_ids``。
    """
    async with _session() as session:
        order = (
            await session.execute(select(Order).where(Order.order_id == order_id))
        ).scalar_one_or_none()
    if order is None:
        raise _amend_error(404, "ORDER_NOT_FOUND", f"订单 {order_id} 不存在", order_id=order_id)
    target_account = await _resolve_amend_account(order, user)

    status = str(order.status).upper()
    if str(order.instance_id) != "manual":
        raise _amend_error(
            409,
            "ORDER_NOT_AMENDABLE_STRATEGY",
            "策略单不允许改价/改量，请撤单后由策略重新下单",
            order_id=order.order_id,
            instance_id=order.instance_id,
        )
    if status not in AMENDABLE_ORDER_STATUSES:
        raise _amend_error(
            409,
            "ORDER_NOT_AMENDABLE",
            (
                f"订单状态 {status} 不可改单（仅 PENDING/SUBMITTED；"
                "部分成交请先撤单再手动重下）"
            ),
            order_id=order.order_id,
            before_status=status,
        )

    filled = Decimal(order.filled_quantity or ZERO)
    limit_price_in = _parse_amend_price(payload.limit_price)
    if limit_price_in is None and payload.quantity is None:
        raise _amend_error(
            422, "AMEND_NO_CHANGE", "改单至少需要 limit_price 或 quantity 之一",
            order_id=order.order_id,
        )
    if limit_price_in is not None:
        if str(order.price_type).upper() != PriceType.LIMIT.value:
            raise _amend_error(
                422,
                "AMEND_PRICE_TYPE",
                "仅限价单可修改价格",
                order_id=order.order_id,
                price_type=order.price_type,
            )
        if limit_price_in <= ZERO:
            raise _amend_error(
                422,
                "AMEND_PRICE_TYPE",
                "限价必须大于 0",
                order_id=order.order_id,
                limit_price=str(limit_price_in),
            )
    if payload.quantity is not None and (
        payload.quantity <= 0 or Decimal(payload.quantity) <= filled
    ):
        raise _amend_error(
            422,
            "AMEND_QUANTITY_BELOW_FILLED",
            f"目标总量必须大于已成交量 {_fmt(filled)}",
            order_id=order.order_id,
            quantity=payload.quantity,
            filled_quantity=_fmt(filled),
        )

    # DB 数值列（QTY numeric(18,4) / MONEY numeric(20,8)）读回带尾零，
    # 统一去尾零后再比较/投递，与项目 _fmt 数值约定一致。
    target_quantity = Decimal(
        format(
            (
                Decimal(payload.quantity)
                if payload.quantity is not None
                else Decimal(order.quantity)
            ).normalize(),
            "f",
        )
    )
    old_limit_price = Decimal(order.limit_price) if order.limit_price is not None else None
    new_limit_price = limit_price_in if limit_price_in is not None else old_limit_price
    if new_limit_price is not None:
        new_limit_price = Decimal(format(new_limit_price.normalize(), "f"))
    price_changed = limit_price_in is not None and old_limit_price != limit_price_in
    quantity_changed = (
        payload.quantity is not None and Decimal(order.quantity) != Decimal(payload.quantity)
    )
    if not price_changed and not quantity_changed:
        raise _amend_error(
            422, "AMEND_NO_CHANGE", "改单未产生任何变化", order_id=order.order_id
        )

    # 每次改单生成全新 signal_id：重下必须是独立订单，不能复用旧幂等键
    # （旧键已被 trade_gateway 占位，复用会被判重复丢弃）。长度上限同
    # manual_order：orders.signal_id 是 varchar(32)。
    new_signal_id = f"manual-{uuid4().hex[:24]}"

    # 严重级并发修复：同一订单同时只允许一个 amend。抢占在审计/撤单之前，
    # 冲突方立即 409 ORDER_AMEND_IN_PROGRESS，不产生任何副作用；成功后
    # 无论 202/504/502/异常都经 finally 释放租约（进程崩溃由 expires_at 兜底）。
    intent_id = await _claim_amend_intent(
        order_id=order.order_id,
        account_id=target_account,
        actor=user.username,
        new_signal_id=new_signal_id,
    )
    # O4-D 硬切：撤单腿/重下腿永远经 outbox（不 direct publish）。
    return await _amend_via_outbox(
        order,
        user,
        payload,
        target_account=target_account,
        status=status,
        filled=filled,
        old_limit_price=old_limit_price,
        target_quantity=target_quantity,
        new_limit_price=new_limit_price,
        new_signal_id=new_signal_id,
        intent_id=intent_id,
    )
