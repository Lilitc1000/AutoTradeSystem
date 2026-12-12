"""撤单 outbox 消费主体：目标预检、暂态分类与撤单结果审计。

职责：
- ``consume_cancel_outbox``：终态回执、账号/过期/目标预检、ACK/REJECTED
  分类与撤回执；
- ``load_cancel_target`` / ``record_cancel_result``：DB 权威目标预检与
  append-only 撤单审计。

边界：只搬编排，不改状态机/回执/审计语义；``router`` 与会话门控仍由
``processes`` 注入，本模块不 import ``processes``。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from ...infrastructure.messaging.bus import MessageBus
from ...infrastructure.persistence.database import database
from ...infrastructure.persistence.models import AuditLog, Order, OrderOutbox
from .order_outbox import TERMINAL_STATUSES as OUTBOX_TERMINAL_STATUSES
from .order_outbox import mark_ack as mark_outbox_ack
from .order_outbox import mark_reject as mark_outbox_reject
from .outbox_consume_status import _cancel_outbox_status_payload
from .outbox_consumer_support import (
    FINISHED_ORDER_STATUSES,
    safe_publish_status,
    write_outbox_state,
)

# 撤单 outbox 消费分支（设计 §23.5）。ACK 时机 = 撤单请求已交给
# ``_AccountRouter.cancel``（含 already_terminal），不等待订单终态。
CANCEL_TARGET_INVALID = "CANCEL_TARGET_INVALID"
CANCEL_TRIPLE_MISSING = "CANCEL_TRIPLE_MISSING"
CANCEL_RESULT_ALREADY_TERMINAL = "ALREADY_TERMINAL"
CANCEL_RESULT_REQUESTED = "CANCEL_REQUESTED"


async def record_cancel_result(detail: dict[str, Any], logger: object) -> None:
    """撤单结果审计（append-only）；落库失败只告警，不影响撤单链路。"""
    try:
        async with database.session() as session:
            session.add(AuditLog(action="order.cancel.result", actor="trade_gateway", detail=detail))
    except Exception as exc:  # noqa: BLE001 - 审计失败不得影响交易
        logger.warning("撤单结果审计落库失败 order_id=%s: %s", detail.get("order_id"), exc)  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 warning


async def load_cancel_target(row: OrderOutbox, account_id: int) -> tuple[str, Order | None]:
    """预检目标订单（DB 权威）：not_found/account_mismatch/terminal/triple_missing/ok。

    查询异常不在此吞掉：调用方按“出口暂态”处理，不写终态（C9）。
    """
    async with database.session() as session:
        order = (await session.execute(select(Order).where(Order.order_id == row.target_order_id))).scalar_one_or_none()
    if order is None:
        return "not_found", None
    if order.account_id is None or int(order.account_id) != int(account_id):
        return "account_mismatch", order
    if str(order.status).upper() in FINISHED_ORDER_STATUSES:
        return "terminal", order
    if order.order_ref in (None, "") or order.front_id is None or order.session_id is None:
        return "triple_missing", order
    return "ok", order


async def consume_cancel_outbox(
    *,
    row: OrderOutbox,
    router: object,
    bus: MessageBus,
    logger: object,
    account_id: int,
    actor: str,
    reason: str | None,
) -> None:
    """带 outbox_id 的撤单：预检判业务终态，router 异常一律暂态（§23.5）。

    分类（INV-O4A-4/8/9）：
    - 行终态 → 只回执，不执行；
    - payload/行账号不一致 → REJECTED(ACCOUNT_MISMATCH) + P0；
    - 过期 → REJECTED(ORDER_EXPIRED)，不执行；
    - 目标不存在/账号不符/三件套缺失 → REJECTED（不重试）；
    - 目标已终态 → ACKED(ALREADY_TERMINAL)，不调 router；
    - ``router.cancel`` 返回（含 already_terminal）→ ACKED；
    - ``router.cancel`` 抛异常（会话未就绪/未激活/resync/网络）→ 不写终态，
      保持 PUBLISHED 等 dispatcher 重发。
    """
    if row.status in OUTBOX_TERMINAL_STATUSES:
        logger.info(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 info
            "撤单 outbox 终态行重复投递，仅回执 outbox_id=%s status=%s result_code=%s",
            row.outbox_id,
            row.status,
            row.result_code,
        )
        await safe_publish_status(
            bus,
            _cancel_outbox_status_payload(
                row,
                outbox_status=str(row.status),
                # 终态行重复投递：``status`` 是撤单业务回执，绝不能回放
                # outbox 行状态（ACKED/REJECTED）。缺业务结果码时用
                # ``REPLAYED`` 明确“仅回执”，避免前端把行状态当订单状态。
                status=str(row.result_code or "REPLAYED"),
                result_code=str(row.result_code or row.status),
                msg="撤单指令已是终态，仅回执",
                replay=True,
            ),
            logger,
        )
        return

    if row.account_id is None or int(row.account_id) != int(account_id):
        logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
            "P0 撤单 outbox 账号不一致，拒绝执行 outbox_id=%s row_account=%s payload_account=%s",
            row.outbox_id,
            row.account_id,
            account_id,
        )
        await write_outbox_state(
            row.outbox_id,
            mark_outbox_reject,
            logger=logger,
            result_code="ACCOUNT_MISMATCH",
            error="payload.account_id 与 outbox 行不一致",
        )
        await safe_publish_status(
            bus,
            _cancel_outbox_status_payload(
                row,
                outbox_status="REJECTED",
                status="REJECTED",
                result_code="ACCOUNT_MISMATCH",
                msg="拒绝撤单：指令账号与 outbox 行不一致",
            ),
            logger,
        )
        return

    if row.expires_at <= datetime.now(UTC):
        logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
            "P0 撤单 outbox 已过期，拒绝执行 outbox_id=%s target_order_id=%s expires_at=%s",
            row.outbox_id,
            row.target_order_id,
            row.expires_at.isoformat(),
        )
        await write_outbox_state(
            row.outbox_id,
            mark_outbox_reject,
            logger=logger,
            result_code="ORDER_EXPIRED",
            error="撤单指令已超过 expires_at",
        )
        await safe_publish_status(
            bus,
            _cancel_outbox_status_payload(
                row,
                outbox_status="REJECTED",
                status="REJECTED",
                result_code="ORDER_EXPIRED",
                msg="拒绝撤单：指令已过期",
            ),
            logger,
        )
        return

    try:
        verdict, order = await load_cancel_target(row, int(row.account_id))
    except Exception as exc:  # noqa: BLE001 - DB 不可用属暂态，不写终态
        logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
            "撤单 outbox 目标预检查询失败（暂态，保持 PUBLISHED 等重发） outbox_id=%s: %s",
            row.outbox_id,
            exc,
        )
        return

    if verdict == "not_found":
        logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
            "P0 撤单 outbox 目标订单不存在，拒绝 outbox_id=%s target_order_id=%s",
            row.outbox_id,
            row.target_order_id,
        )
        await write_outbox_state(
            row.outbox_id,
            mark_outbox_reject,
            logger=logger,
            result_code=CANCEL_TARGET_INVALID,
            error="撤单目标订单不存在",
        )
        await safe_publish_status(
            bus,
            _cancel_outbox_status_payload(
                row,
                outbox_status="REJECTED",
                status="REJECTED",
                result_code=CANCEL_TARGET_INVALID,
                msg="拒绝撤单：目标订单不存在",
            ),
            logger,
        )
        return
    if verdict == "account_mismatch":
        logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
            "P0 撤单 outbox 目标订单账号不一致，拒绝 outbox_id=%s target=%s",
            row.outbox_id,
            row.target_order_id,
        )
        await write_outbox_state(
            row.outbox_id,
            mark_outbox_reject,
            logger=logger,
            result_code="ACCOUNT_MISMATCH",
            error="目标订单账号与 outbox 行不一致",
        )
        await safe_publish_status(
            bus,
            _cancel_outbox_status_payload(
                row,
                outbox_status="REJECTED",
                status="REJECTED",
                result_code="ACCOUNT_MISMATCH",
                msg="拒绝撤单：目标订单账号不一致",
            ),
            logger,
        )
        return
    if verdict == "terminal":
        terminal_status = str(order.status).upper() if order is not None else "TERMINAL"
        logger.info(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 info
            "撤单 outbox 目标已终态 %s，ACKED(ALREADY_TERMINAL) outbox_id=%s",
            terminal_status,
            row.outbox_id,
        )
        await write_outbox_state(
            row.outbox_id,
            mark_outbox_ack,
            logger=logger,
            result_code=CANCEL_RESULT_ALREADY_TERMINAL,
        )
        await record_cancel_result(
            {
                "order_id": row.target_order_id,
                "account_id": row.account_id,
                "result": "already_terminal",
                "status": terminal_status,
                "actor": actor,
                "reason": reason,
                "outbox_id": row.outbox_id,
                "source": "trade.order.cancel.outbox",
            },
            logger,
        )
        await safe_publish_status(
            bus,
            _cancel_outbox_status_payload(
                row,
                outbox_status="ACKED",
                status=terminal_status,
                result_code=CANCEL_RESULT_ALREADY_TERMINAL,
                msg=f"订单已是终态 {terminal_status}，无需撤单",
                already_terminal=True,
            ),
            logger,
        )
        return
    if verdict == "triple_missing":
        logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
            "撤单 outbox 目标缺 CTP 三件套，拒绝（人工/对账处理）outbox_id=%s target_order_id=%s",
            row.outbox_id,
            row.target_order_id,
        )
        await write_outbox_state(
            row.outbox_id,
            mark_outbox_reject,
            logger=logger,
            result_code=CANCEL_TRIPLE_MISSING,
            error="目标订单缺少 order_ref/front_id/session_id",
        )
        await safe_publish_status(
            bus,
            _cancel_outbox_status_payload(
                row,
                outbox_status="REJECTED",
                status="REJECTED",
                result_code=CANCEL_TRIPLE_MISSING,
                msg="拒绝撤单：目标订单缺少 CTP 三件套",
            ),
            logger,
        )
        return

    # 预检通过：交给账号路由（reduce-only 门控在 _AccountRouter.cancel 内部）。
    try:
        result = await router.cancel(  # type: ignore[attr-defined]  # router 以 object 注入，运行时方法 cancel 不在静态类型上
            row.target_order_id, int(row.account_id), actor=actor, reason=reason
        )
    except Exception as exc:  # noqa: BLE001 - 会话/账号/resync/网络一律暂态
        logger.warning(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 warning
            "撤单 outbox 路由异常（暂态，保持 PUBLISHED 等重发）outbox_id=%s target_order_id=%s: %s",
            row.outbox_id,
            row.target_order_id,
            exc,
        )
        return

    terminal = bool(result.get("already_terminal"))
    status = str(result.get("status") or (CANCEL_RESULT_ALREADY_TERMINAL if terminal else CANCEL_RESULT_REQUESTED))
    result_code = CANCEL_RESULT_ALREADY_TERMINAL if terminal else CANCEL_RESULT_REQUESTED
    await write_outbox_state(
        row.outbox_id,
        mark_outbox_ack,
        logger=logger,
        result_code=result_code,
    )
    await record_cancel_result(
        {
            "order_id": row.target_order_id,
            "account_id": int(row.account_id),
            "result": "already_terminal" if terminal else "accepted",
            "status": status,
            "order_ref": result.get("order_ref"),
            "front_id": result.get("front_id"),
            "session_id": result.get("session_id"),
            "actor": actor,
            "reason": reason,
            "outbox_id": row.outbox_id,
            "source": "trade.order.cancel.outbox",
        },
        logger,
    )
    await safe_publish_status(
        bus,
        _cancel_outbox_status_payload(
            row,
            outbox_status="ACKED",
            status=status,
            result_code=result_code,
            msg=(f"订单已是终态 {status}，无需撤单" if terminal else "撤单请求已下发，等待柜台终态 CANCELLED"),
            already_terminal=terminal,
        ),
        logger,
    )
    logger.info(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 info
        "撤单 outbox 已处理 outbox_id=%s target_order_id=%s status=%s",
        row.outbox_id,
        row.target_order_id,
        status,
    )
