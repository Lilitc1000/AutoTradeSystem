"""outbox 消费状态：信封识别、状态回执与执行前状态判定（O1-C/O2-B/O4-A）。

职责：
- 识别 outbox 信封（``outbox_id``），构建订单/撤单状态回执；
- 为消费编排提供订单投影与策略 intent 状态判定（``submitted`` /
  ``orphan`` / ``unknown``、``active`` / ``inactive`` / ``unknown``）；
- 回执字段、错误码与日志语义保持与进程内实现逐字一致。

边界：本模块不消费总线、不执行订单、不写 outbox 状态；消费编排位于
``order_outbox_consumer`` / ``outbox_order_execution`` / ``outbox_cancel_execution``。
DB 读取只做状态判定，查询异常按原口径返回 ``unknown`` 或交给调用方，绝不改写成放行。
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select

from ....common.order_dto import OrderCommand
from ...infrastructure.persistence.database import database
from ...infrastructure.persistence.models import Order, OrderOutbox, StrategyOrderIntent
from .order_outbox import SUBMITTED_ORDER_STATUSES
from .order_projection import RESERVATION_REASON

logger = logging.getLogger(__name__)


def _outbox_id_from_payload(payload: dict[str, object]) -> str | None:
    """识别 outbox 信封；无 outbox_id 返回 None（O4-D 后视为非法并丢弃）。"""
    raw = payload.get("outbox_id")
    if raw in (None, ""):
        return None
    return str(raw)


# 订单已交柜台/已终态：重复投递只能 ACKED，不得再次下发。
# 与 order_outbox.SUBMITTED_ORDER_STATUSES 同源，避免两处状态集合漂移。
_SUBMITTED_ORDER_STATUSES = SUBMITTED_ORDER_STATUSES

# O2-B（INV-O2-7）：策略单执行前的 intent 活动门控。outbox ``signal_id`` 即
# ``strategy_order_intents.intent_id``（``build_order_payload`` 同源）。
OUTBOX_STRATEGY_ACTIVE_INTENTS = frozenset({"EXECUTING", "UNKNOWN"})


def _outbox_status_payload(row: OrderOutbox, command: OrderCommand) -> dict[str, Any]:
    """outbox 回执（trade.order.status）；不伪造成交状态，只暴露投递语义。"""
    return {
        "contract": command.contract,
        "symbol": command.symbol,
        "instance_id": command.instance_id,
        "signal_id": command.signal_id,
        "account_id": command.account_id,
        "idempotency_key": command.idempotency_key,
        "order_id": row.order_id,
        "outbox_id": row.outbox_id,
        "batch_id": row.batch_id,
        "outbox_status": row.status,
        "result_code": row.result_code,
        "status": row.status,
        "replay": True,
    }


async def _outbox_order_state(command: OrderCommand) -> str:
    """占位失败时查 orders：``submitted`` / ``orphan`` / ``unknown``。

    - ``submitted``：已下发（有 OrderRef）或已进入柜台终态，可安全 ACK；
    - ``orphan``：仍有占位标记（``RESERVATION_REASON``）且无 OrderRef，
      即占位成功但未下发；
    - ``unknown``：行不可见或状态无法判定——保持 PUBLISHED 等重发，绝不
      凭猜测写 DEAD（S2：执行中被重发的占位行不得被误判孤儿）。
    """
    async with database.session() as session:
        row = (
            await session.execute(
                select(Order).where(Order.idempotency_key == command.idempotency_key)
            )
        ).scalar_one_or_none()
    if row is None:
        # 占位返回 False 必有行；行被删/不可见时没有“占位未下发”的证据。
        return "unknown"
    if row.order_ref not in (None, "") or str(row.status).upper() in _SUBMITTED_ORDER_STATUSES:
        return "submitted"
    if (
        str(row.status).upper() == "PENDING"
        and row.reject_reason == RESERVATION_REASON
    ):
        return "orphan"
    return "unknown"


async def _strategy_outbox_intent_state(row: OrderOutbox) -> str:
    """策略 outbox 关联 intent 的活动态（INV-O2-7，三态判定）。

    - ``active``：intent 存在、实例/账号匹配且 ``EXECUTING/UNKNOWN``；
    - ``inactive``：intent 不存在、已终态或归属不一致 → 拒绝执行；
    - ``unknown``：查询异常（DB 不可用）→ fail-closed：不执行，也**不写
      终态**，保持 PUBLISHED 等 dispatcher 重发（DB 不可用 ≠ intent 已取消）。
    """
    signal_id = str(row.signal_id or "").strip()
    if not signal_id:
        return "inactive"
    try:
        async with database.session() as session:
            intent = (
                await session.execute(
                    select(StrategyOrderIntent).where(
                        StrategyOrderIntent.intent_id == signal_id
                    )
                )
            ).scalar_one_or_none()
    except Exception as exc:  # noqa: BLE001 - DB 不可用绝不放行策略单
        logger.error(
            "P0 策略 outbox intent 门控查询失败（保持 PUBLISHED 等重发）"
            " outbox_id=%s signal_id=%s: %s",
            row.outbox_id,
            signal_id,
            exc,
        )
        return "unknown"
    if intent is None:
        return "inactive"
    if str(intent.instance_id) != str(row.instance_id):
        return "inactive"
    # 归属必须精确一致：intent 缺账号（历史行）或与 outbox 行账号不同都
    # fail-closed，避免把 A 账号的策略意图发到 B 账号柜台。
    if row.account_id is None or intent.account_id is None:
        return "inactive"
    if int(intent.account_id) != int(row.account_id):
        return "inactive"
    if str(intent.status).upper() not in OUTBOX_STRATEGY_ACTIVE_INTENTS:
        return "inactive"
    return "active"


# O4-A：撤单 outbox 回执的指令种类；ACK 时机 = 撤单请求已交给
# ``_AccountRouter.cancel``（含 already_terminal），不等待订单终态。
CANCEL_COMMAND_TYPE = "CANCEL"


def _cancel_outbox_status_payload(
    row: OrderOutbox,
    *,
    outbox_status: str,
    status: str,
    result_code: str,
    msg: str,
    already_terminal: bool = False,
    replay: bool = False,
) -> dict[str, Any]:
    """撤单 outbox 回执（trade.order.status）；不伪造成交/终态。

    ``outbox_status`` 是 outbox 行状态（ACKED/REJECTED/…），``status`` 是撤单
    业务回执（CANCEL_REQUESTED/目标订单终态/REJECTED）。二者口径分离，与
    ORDER 的 ``_outbox_status_payload`` 一致；不得把业务状态写进
    ``outbox_status``。
    """
    return {
        "order_id": row.target_order_id,
        "account_id": row.account_id,
        "outbox_id": row.outbox_id,
        "command_type": CANCEL_COMMAND_TYPE,
        "outbox_status": outbox_status,
        "result_code": result_code,
        "status": status,
        "already_terminal": already_terminal,
        "replay": replay,
        "msg": msg,
    }
