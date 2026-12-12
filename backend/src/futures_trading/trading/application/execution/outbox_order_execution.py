"""订单 outbox 消费主体：门控顺序、outbox 状态回执与 intent 活动判定。

职责：
- ``consume_outbox_order``：终态回执、账号/过期/intent 门控、对账/出口暂态、
  权限/行情/R-10/幂等占位门控、执行与 ACK/REJECTED/DEAD 回执；
- ``record_intent_not_active``：intent 非活动拒绝的 audit + P1 证据。

边界：本模块只搬编排，不合并/重排任何判定；门控顺序、错误码、日志语义与
Redis/DB 事务边界保持进程内实现逐字一致。外部运行时（executor/bus/logger/
回调）全部显式注入，不依赖 ``processes``。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from futures_trading.common.risk_severity import RiskSeverity

from ....common.order_dto import OrderCommand
from ...infrastructure.market_data.quote_reader import QuoteUnavailableReason
from ...infrastructure.messaging.bus import MessageBus
from ...infrastructure.persistence.database import database
from ...infrastructure.persistence.models import AuditLog, OrderOutbox, RiskEvent
from ..risk_protection import MarginDenial, data_unavailable_denial
from .order_outbox import TERMINAL_STATUSES as OUTBOX_TERMINAL_STATUSES
from .order_outbox import (
    mark_ack as mark_outbox_ack,
)
from .order_outbox import (
    mark_dead as mark_outbox_dead,
)
from .order_outbox import (
    mark_reject as mark_outbox_reject,
)
from .outbox_consume_status import (
    _outbox_order_state,
    _outbox_status_payload,
    _strategy_outbox_intent_state,
)
from .outbox_consumer_support import (
    QUOTE_UNAVAILABLE,
    ExecutionQuoteDenial,
    OrderPermissionDenial,
    deny_order_by_margin,
    deny_order_by_permission,
    deny_order_by_quote,
    is_reduce_only,
    safe_publish_status,
    write_outbox_state,
)

# 权限校验里的基础设施暂态：不写 outbox 终态，等 dispatcher 重发。
_OUTBOX_TRANSIENT_PERMISSION_CODES = frozenset({"PERMISSION_DB_UNAVAILABLE"})

# （INV-O2-7）：策略单执行前的 intent 活动门控。outbox ``signal_id`` 即
# ``strategy_order_intents.intent_id``（``build_order_payload`` 同源）。
STRATEGY_OUTBOX_SOURCE = "STRATEGY"
OUTBOX_INTENT_NOT_ACTIVE = "INTENT_NOT_ACTIVE"
AUDIT_OUTBOX_INTENT_NOT_ACTIVE = "trade.outbox_intent_not_active"


async def record_intent_not_active(row: OrderOutbox, command: OrderCommand, logger: object) -> None:
    """intent 非活动拒绝证据（audit + P1 risk）；失败不得阻断拒绝落终态。"""
    detail = {
        "outbox_id": row.outbox_id,
        "intent_id": row.signal_id,
        "instance_id": row.instance_id,
        "account_id": row.account_id,
        "contract": command.contract,
        "idempotency_key": command.idempotency_key,
        "result_code": OUTBOX_INTENT_NOT_ACTIVE,
    }
    try:
        async with database.session() as session:
            session.add(
                AuditLog(
                    action=AUDIT_OUTBOX_INTENT_NOT_ACTIVE,
                    actor="system",
                    detail=detail,
                )
            )
            session.add(
                RiskEvent(
                    rule=OUTBOX_INTENT_NOT_ACTIVE,
                    severity=RiskSeverity.HIGH,
                    instance_id=row.instance_id,
                    detail=detail,
                )
            )
    except Exception as exc:  # noqa: BLE001 - 证据失败不阻断 outbox 终止
        logger.warning(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 warning
            "策略 outbox intent 非活动证据写入失败 outbox_id=%s: %s",
            row.outbox_id,
            exc,
        )


async def consume_outbox_order(
    *,
    row: OrderOutbox,
    command: OrderCommand,
    executor: object,
    bus: MessageBus,
    logger: object,
    allowed: Callable[[], bool] | None,
    prepare: Callable[[str, int | None], Awaitable[None]] | None,
    reserve: Callable[[OrderCommand], Awaitable[bool]] | None,
    reject: Callable[[OrderCommand, str, bool], Awaitable[None]] | None,
    permission_check: Callable[[OrderCommand], Awaitable[OrderPermissionDenial | None]] | None,
    quote_check: Callable[[OrderCommand], Awaitable[ExecutionQuoteDenial | None]] | None,
    margin_check: Callable[[OrderCommand], Awaitable[MarginDenial | None]] | None,
    ready_check: Callable[[OrderCommand], None] | None,
) -> None:
    """消费带 outbox_id 的指令：保持现有门控顺序，并把结论写回 outbox 状态。

    状态口径（设计 §7.1/§7.2/§7.3）：
    - 终态行只重发回执，不执行；
    - 账号不一致/过期/出口前业务拒绝 → REJECTED（终态不重发）；
    - 基础设施/出口未就绪（DB、占位存储、CTP 未连接、对账/resync）→ 不写
      终态，保持 PUBLISHED 由 dispatcher 超时重发；
    - 占位失败：订单已下发/终态 → ACKED(DUPLICATE_SUPPRESSED)；占位孤儿 →
      DEAD(RESERVATION_ORPHAN)+P0，不自动接管；
    - 执行成功/已交柜台异常 → ACKED；未交柜台异常 → REJECTED。
    """
    if row.status in OUTBOX_TERMINAL_STATUSES:
        logger.info(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 info
            "outbox 终态行重复投递，仅回执 outbox_id=%s status=%s result_code=%s",
            row.outbox_id,
            row.status,
            row.result_code,
        )
        await safe_publish_status(bus, _outbox_status_payload(row, command), logger)
        return

    # INV-O7/O14：payload.account_id 必须等于行 account_id；不一致绝不执行。
    if row.account_id is None or command.account_id is None or int(row.account_id) != int(command.account_id):
        logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
            "P0 outbox 账号不一致，拒绝执行 outbox_id=%s row_account=%s payload_account=%s",
            row.outbox_id,
            row.account_id,
            command.account_id,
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
            {
                **_outbox_status_payload(row, command),
                "outbox_status": "REJECTED",
                "result_code": "ACCOUNT_MISMATCH",
                "status": "REJECTED",
                "msg": "拒绝执行：指令账号与 outbox 行不一致",
            },
            logger,
        )
        return

    # INV-O6：过期判定只用 DB 行权威 aware datetime，禁止比较 payload 字符串。
    if row.expires_at <= datetime.now(UTC):
        logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
            "P0 outbox 指令已过期，拒绝执行 outbox_id=%s expires_at=%s",
            row.outbox_id,
            row.expires_at.isoformat(),
        )
        await write_outbox_state(
            row.outbox_id,
            mark_outbox_reject,
            logger=logger,
            result_code="ORDER_EXPIRED",
            error="指令已超过 expires_at",
        )
        await safe_publish_status(
            bus,
            {
                **_outbox_status_payload(row, command),
                "outbox_status": "REJECTED",
                "result_code": "ORDER_EXPIRED",
                "status": "REJECTED",
                "msg": "拒绝执行：指令已过期",
            },
            logger,
        )
        return

    # INV-O2-7：策略单（source=STRATEGY）执行前必须确认关联 intent 仍活动。
    # 门控 fail-closed：查询异常不执行、不写终态（等重发）；非活动 →
    # REJECTED(INTENT_NOT_ACTIVE)，绝不报单。手动单不受影响。
    if str(row.source).upper() == STRATEGY_OUTBOX_SOURCE:
        intent_state = await _strategy_outbox_intent_state(row)
        if intent_state == "unknown":
            return
        if intent_state != "active":
            logger.warning(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 warning
                "拒绝 outbox 报单: INTENT_NOT_ACTIVE outbox_id=%s signal_id=%s instance_id=%s",
                row.outbox_id,
                row.signal_id,
                row.instance_id,
            )
            await record_intent_not_active(row, command, logger)
            await write_outbox_state(
                row.outbox_id,
                mark_outbox_reject,
                logger=logger,
                result_code=OUTBOX_INTENT_NOT_ACTIVE,
                error="关联策略 intent 不存在或已非活动",
            )
            await safe_publish_status(
                bus,
                {
                    **_outbox_status_payload(row, command),
                    "outbox_status": "REJECTED",
                    "result_code": OUTBOX_INTENT_NOT_ACTIVE,
                    "status": "REJECTED",
                    "msg": "拒绝执行：策略意图已取消/失效",
                },
                logger,
            )
            return

    # F-09 决策 B：对账未通过只阻断新开仓；outbox 下属出口暂态（不写终态）。
    if allowed is not None and not is_reduce_only(command) and not allowed():
        logger.warning(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 warning
            "outbox 指令暂缓：本地与柜台对账未通过，保持 PUBLISHED 等重发 outbox_id=%s contract=%s",
            row.outbox_id,
            command.contract,
        )
        return

    # 出口暂态（账号未激活/未连接/对账/resync）：不占位、不写终态。
    if ready_check is not None:
        try:
            ready_check(command)
        except Exception as exc:  # noqa: BLE001 - 出口未就绪属暂态，禁止写终态
            logger.warning(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 warning
                "outbox 出口未就绪，保持 PUBLISHED 等重发 outbox_id=%s account_id=%s: %s",
                row.outbox_id,
                command.account_id,
                exc,
            )
            return

    if permission_check is not None:
        try:
            denied = await permission_check(command)
        except Exception as exc:  # noqa: BLE001 - DB 不可用属暂态，禁止写终态
            logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
                "outbox 权限校验异常（暂态，保持 PUBLISHED）outbox_id=%s: %s",
                row.outbox_id,
                exc,
            )
            return
        if denied is not None:
            if denied.reason_code in _OUTBOX_TRANSIENT_PERMISSION_CODES:
                logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
                    "outbox 权限校验暂态失败（保持 PUBLISHED）outbox_id=%s reason=%s",
                    row.outbox_id,
                    denied.reason_code,
                )
                return
            logger.warning(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 warning
                "拒绝 outbox 报单: 权限已撤销 outbox_id=%s account_id=%s reason=%s",
                row.outbox_id,
                command.account_id,
                denied.reason,
            )
            try:
                await deny_order_by_permission(bus, command, denied, logger)
            except Exception as exc:  # noqa: BLE001 - 拒绝回执不得退出消费循环
                logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
                    "outbox 权限拒绝回执异常 outbox_id=%s: %s", row.outbox_id, exc
                )
            await write_outbox_state(
                row.outbox_id,
                mark_outbox_reject,
                logger=logger,
                result_code=denied.reason_code,
                error=denied.reason,
            )
            return

    if quote_check is not None:
        try:
            quote_denied = await quote_check(command)
        except Exception as exc:  # noqa: BLE001 - 行情门异常按现有 fail-closed 拒绝
            logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
                "outbox 执行行情门异常，按 QUOTE_UNAVAILABLE 拒绝 outbox_id=%s: %s",
                row.outbox_id,
                exc,
            )
            quote_denied = ExecutionQuoteDenial(
                QUOTE_UNAVAILABLE,
                f"执行行情门异常：{exc}",
                {
                    "reason": QuoteUnavailableReason.REDIS_UNAVAILABLE.value,
                    "environment": None,
                    "account_id": command.account_id,
                    "contract": command.contract,
                    "error": str(exc),
                },
            )
        if quote_denied is not None:
            # 首批口径：行情不可用仍按现有 fail-closed 终态 REJECTED，
            # 不做 expires_at 窗口内的延迟重试（禁止“晚到执行”）。
            logger.warning(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 warning
                "拒绝 outbox 报单: QUOTE_UNAVAILABLE outbox_id=%s contract=%s reason=%s",
                row.outbox_id,
                command.contract,
                quote_denied.detail.get("reason"),
            )
            try:
                await deny_order_by_quote(bus, command, quote_denied, logger)
            except Exception as exc:  # noqa: BLE001 - 拒绝回执不得退出消费循环
                logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
                    "outbox 行情拒绝回执异常 outbox_id=%s: %s", row.outbox_id, exc
                )
            await write_outbox_state(
                row.outbox_id,
                mark_outbox_reject,
                logger=logger,
                result_code=quote_denied.reason_code,
                error=quote_denied.message,
            )
            return

    if margin_check is not None:
        try:
            margin_denied = await margin_check(command)
        except Exception as exc:  # noqa: BLE001 - R-10 守卫异常按现有 fail-closed 拒绝
            logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
                "outbox R-10 守卫异常，拒绝报单 outbox_id=%s: %s", row.outbox_id, exc
            )
            margin_denied = data_unavailable_denial(command, f"风控评估异常: {exc}")
        if margin_denied is not None:
            logger.warning(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 warning
                "拒绝 outbox 报单: R-10 %s outbox_id=%s account_id=%s",
                margin_denied.error_code,
                row.outbox_id,
                command.account_id,
            )
            try:
                await deny_order_by_margin(bus, command, margin_denied, logger)
            except Exception as exc:  # noqa: BLE001 - 拒绝回执不得退出消费循环
                logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
                    "outbox R-10 拒绝回执异常 outbox_id=%s: %s", row.outbox_id, exc
                )
            await write_outbox_state(
                row.outbox_id,
                mark_outbox_reject,
                logger=logger,
                result_code=margin_denied.error_code,
                error=margin_denied.message,
            )
            return

    if reserve is not None:
        try:
            claimed = await reserve(command)
        except Exception as exc:  # noqa: BLE001 - DB 不可用属基础设施暂态，保持 PUBLISHED
            logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
                "outbox 幂等占位失败（暂态，保持 PUBLISHED）outbox_id=%s: %s",
                row.outbox_id,
                exc,
            )
            return
        if not claimed:
            try:
                outcome = await _outbox_order_state(command)
            except Exception as exc:  # noqa: BLE001 - 查询失败按暂态处理，禁止贸然写终态
                logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
                    "outbox 重复投递订单状态查询失败（暂态）outbox_id=%s: %s",
                    row.outbox_id,
                    exc,
                )
                return
            if outcome == "submitted":
                logger.warning(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 warning
                    "outbox 重复投递已抑制（订单已下发/终态）outbox_id=%s key=%s",
                    row.outbox_id,
                    command.idempotency_key,
                )
                await write_outbox_state(
                    row.outbox_id,
                    mark_outbox_ack,
                    logger=logger,
                    result_code="DUPLICATE_SUPPRESSED",
                )
                await safe_publish_status(
                    bus,
                    {
                        **_outbox_status_payload(row, command),
                        "outbox_status": "ACKED",
                        "result_code": "DUPLICATE_SUPPRESSED",
                        "status": "ACKED",
                        "msg": "重复投递已抑制：订单已下发，不重复报单",
                    },
                    logger,
                )
                return
            if outcome == "orphan":
                logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
                    "P0 outbox 占位孤儿（占位成功未下发），转 DEAD 人工处理 outbox_id=%s order_id=%s",
                    row.outbox_id,
                    row.order_id,
                )
                await write_outbox_state(
                    row.outbox_id,
                    mark_outbox_dead,
                    logger=logger,
                    result_code="RESERVATION_ORPHAN",
                    error="占位成功但未下发柜台，拒绝自动接管",
                )
                return
            # unknown：没有“占位未下发”的硬证据（行不可见/状态未定）。
            # 保持 PUBLISHED 由 dispatcher 超时/年龄上限收敛，不凭猜测写终态。
            logger.warning(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 warning
                "outbox 重复投递但订单状态未定（保持 PUBLISHED 等重发）outbox_id=%s key=%s",
                row.outbox_id,
                command.idempotency_key,
            )
            return

    try:
        if prepare is not None:
            await prepare(command.symbol, command.account_id)
        result = await executor.execute(command)  # type: ignore[attr-defined]  # executor 以 object 注入，运行时方法 execute 不在静态类型上
    except Exception as exc:
        logger.exception("outbox 指令执行异常 outbox_id=%s: %s", row.outbox_id, exc)  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 exception
        probe = getattr(executor, "has_submitted", None)
        submitted = bool(probe(command)) if callable(probe) else False
        if reserve is not None and reject is not None:
            try:
                await reject(command, str(exc), submitted)
            except Exception as reject_exc:  # noqa: BLE001 - 终态失败不得拖垮出口
                logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
                    "outbox 占位行终态写入异常 outbox_id=%s: %s",
                    row.outbox_id,
                    reject_exc,
                )
        if submitted:
            await write_outbox_state(
                row.outbox_id,
                mark_outbox_ack,
                logger=logger,
                result_code="EXECUTION_ERROR_SUBMITTED",
            )
        else:
            await write_outbox_state(
                row.outbox_id,
                mark_outbox_reject,
                logger=logger,
                result_code="EXECUTION_FAILED_BEFORE_SUBMIT",
                error=str(exc)[:500],
            )
        await safe_publish_status(
            bus,
            {
                **_outbox_status_payload(row, command),
                "outbox_status": "ACKED" if submitted else "REJECTED",
                "status": "ERROR",
                "msg": str(exc),
            },
            logger,
        )
        return

    await write_outbox_state(row.outbox_id, mark_outbox_ack, logger=logger, result_code="EXECUTED")
    await safe_publish_status(
        bus,
        {
            "contract": command.contract,
            "symbol": command.symbol,
            "instance_id": command.instance_id,
            "signal_id": command.signal_id,
            "account_id": command.account_id,
            "status": "FILLED" if result.completed else "PARTIAL",
            "requested": str(result.requested),
            "filled": str(result.filled),
            "remaining": str(result.remaining),
            "avg_price": str(result.avg_price) if result.avg_price else None,
            "attempts": result.attempts,
        },
        logger,
    )
    logger.info(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 info
        "outbox 指令完成 outbox_id=%s filled=%s/%s avg=%s attempts=%s",
        row.outbox_id,
        result.filled,
        result.requested,
        result.avg_price,
        result.attempts,
    )
