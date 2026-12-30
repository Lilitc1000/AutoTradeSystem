"""outbox 消费公共件：频道/状态回执、指令解析、拒绝回执与门控常量。

职责：
- 定义交易出口消费使用的总线频道、终态集合与行情/意图拒绝常量；
- 提供 ``publish_status``（全局 + 账号作用域双写）及其安全包装、
  ``write_outbox_state`` 条件状态写回；
- 提供总线 payload → ``OrderCommand`` 解析与权限/行情/R-10 拒绝回执。

边界：本模块不订阅总线、不执行订单；消费编排在
``order_outbox_consumer`` / ``outbox_order_execution`` /
``outbox_cancel_execution``。任何拒绝回执失败都只告警，不改变交易结论。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Protocol

from futures_trading.common.order_contract import Direction, Offset, PriceType
from futures_trading.common.risk_severity import RiskSeverity

from ....common.account_ports import PERMISSION_REVOKED_RULE
from ....common.order_dto import OrderCommand
from ....common.types import Price, Quantity
from ...infrastructure.messaging.bus import MessageBus
from ...infrastructure.persistence.database import database
from ...infrastructure.persistence.models import AuditLog, RiskEvent, StrategyLog
from ..risk_protection import MARGIN_RISK_AUDIT_ACTION, MarginDenial
from .executor import ExecutionResult

logger = logging.getLogger(__name__)


class OrderExecutorLike(Protocol):
    """outbox 执行器协议：只声明消费所需的 ``execute``，避免 application 依赖 processes。"""

    async def execute(self, command: OrderCommand) -> ExecutionResult: ...


class CancelRouterLike(Protocol):
    """outbox 撤单路由协议：与 ``_AccountRouter.cancel`` 结构一致（processes 在装配层注入）。"""

    async def cancel(
        self,
        order_id: str,
        account_id: int | None,
        *,
        actor: str = "",
        reason: str | None = None,
        attempt_key: str | None = None,
    ) -> dict[str, Any]: ...


ORDER_CHANNEL = "trade.order"
CANCEL_CHANNEL = "trade.order.cancel"
STATUS_CHANNEL = "trade.order.status"
FINISHED_ORDER_STATUSES = frozenset({"FILLED", "CANCELLED", "REJECTED"})

QUOTE_UNAVAILABLE = "QUOTE_UNAVAILABLE"
QUOTE_AUDIT_ACTION = "trade.order.quote_rejected"


def symbol_of(contract: str) -> str:
    """合约代码 → 品种符号（rb2601 → rb）。"""
    return "".join(ch for ch in contract if not ch.isdigit())


def payload_to_command(payload: dict[str, object]) -> OrderCommand:
    """总线 JSON → OrderCommand（协议见 bus.py：trade.order）。"""

    def optional_decimal(key: str) -> Decimal | None:
        raw = payload.get(key)
        return Decimal(str(raw)) if raw not in (None, "") else None

    limit = optional_decimal("limit_price")
    stop_loss = optional_decimal("stop_loss_price")
    take_profit = optional_decimal("take_profit_price")
    trail_distance = optional_decimal("trail_distance")
    command = OrderCommand(
        instance_id=str(payload.get("instance_id", "")),
        contract=str(payload.get("contract", "")),
        symbol=str(payload.get("symbol", "")) or symbol_of(str(payload.get("contract", ""))),
        direction=Direction(str(payload.get("direction", "LONG"))),
        offset=Offset(str(payload.get("offset", "OPEN"))),
        quantity=Quantity(Decimal(str(payload.get("quantity", "0")))),
        price_type=PriceType(str(payload.get("price_type", "LIMIT"))),
        limit_price=Price(limit) if limit is not None else None,
        signal_id=(str(payload["signal_id"]) if payload.get("signal_id") else None),
        account_id=(int(str(payload["account_id"])) if payload.get("account_id") else None),
        # 保护单字段必须在总线往返中保留，否则 trade.fill 不带止损止盈，
        # FillWriter 不会建保护单。
        stop_loss_price=Price(stop_loss) if stop_loss is not None else None,
        take_profit_price=Price(take_profit) if take_profit is not None else None,
        trailing_mode=str(payload.get("trailing_mode") or "NONE"),
        trail_distance=trail_distance,
        round_id=(str(payload["round_id"]) if payload.get("round_id") else None),
    )
    # F-82：发送端生成幂等键，接收端必须校验一致；缺失或不等都说明协议/
    # 信封被篡改，直接丢弃（fail-closed，不带病下单）。
    sent_key = payload.get("idempotency_key")
    if sent_key in (None, ""):
        raise ValueError("缺少 idempotency_key，拒绝下单")
    if str(sent_key) != command.idempotency_key:
        raise ValueError(f"idempotency_key 不一致: payload={sent_key} 计算={command.idempotency_key}")
    return command


@dataclass(frozen=True)
class OrderPermissionDenial:
    """出口权限拒绝（B-014）：原因码 + 用户可读文案 + 审计 detail 扩展。"""

    reason_code: str
    reason: str
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ExecutionQuoteDenial:
    """执行行情门拒绝（§10.1）：只允许本账号执行源，不可用即 fail-closed。"""

    reason_code: str
    message: str
    detail: dict[str, Any]


def is_reduce_only(command: Any) -> bool:
    """F-09 决策 B：非 OPEN 的指令视为只减仓（平仓/平今/平昨）。

    对账未通过时只放行降风险动作；缺失/非法 offset 按开仓处理（fail-closed）。
    """
    return str(getattr(command, "offset", "")).upper() != "OPEN"


async def publish_status(bus: Any, payload: dict[str, Any]) -> None:
    """发布订单状态：全局频道 + 账号作用域频道双写。

    全局 `trade.order.status` 保留给内部消费者；SSE 只允许
    `trade.order.status.acct.<account_id>`。account_id 缺失时只发全局，
    不猜测账号（fail-closed）。
    """
    await bus.publish(STATUS_CHANNEL, payload)
    account_id = payload.get("account_id")
    if account_id in (None, ""):
        return
    try:
        scoped_account_id = int(account_id)
    except (TypeError, ValueError):
        # 非法账号只影响作用域频道的可见性，不能拖垮全局状态发布
        logger.warning("订单状态 account_id 非法，跳过作用域双写: %r", account_id)
        return
    await bus.publish(f"{STATUS_CHANNEL}.acct.{scoped_account_id}", payload)


async def safe_publish_status(bus: Any, payload: dict[str, Any], logger: logging.Logger) -> None:
    """状态回执失败不得影响 outbox/orders（前端由查询接口补偿）。"""
    try:
        await publish_status(bus, payload)
    except Exception as exc:  # noqa: BLE001 - 回执失败不得拖垮出口
        logger.warning(
            "outbox 状态回执发布失败 outbox_id=%s: %s",
            payload.get("outbox_id"),
            exc,
        )


async def write_outbox_state(
    outbox_id: str,
    writer: Callable[..., Awaitable[bool]],
    *,
    logger: logging.Logger,
    **kwargs: Any,
) -> bool:
    """条件更新 outbox 状态；写失败只告警（ack 失败不能回滚已执行订单）。"""
    try:
        return bool(await writer(outbox_id, **kwargs))
    except Exception as exc:  # noqa: BLE001 - 状态写失败由重发幂等收敛
        logger.error(
            "outbox 状态写回失败 outbox_id=%s writer=%s result_code=%s: %s",
            outbox_id,
            getattr(writer, "__name__", writer),
            kwargs.get("result_code"),
            exc,
        )
        return False


async def deny_order_by_permission(
    bus: MessageBus,
    command: OrderCommand,
    denial: OrderPermissionDenial,
    logger: logging.Logger,
) -> None:
    """权限拒绝：不下柜台，写 P0 风险事件/审计并回 ERROR 回执（INV-87-3/5/14）。"""
    detail = dict(denial.detail)
    detail.setdefault("instance_id", command.instance_id)
    detail.setdefault("account_id", command.account_id)
    detail.setdefault("contract", command.contract)
    detail.setdefault("signal_id", command.signal_id)
    detail.setdefault("source", ORDER_CHANNEL)
    try:
        async with database.session() as session:
            session.add(
                RiskEvent(
                    rule=PERMISSION_REVOKED_RULE,
                    severity=RiskSeverity.CRITICAL,
                    instance_id=command.instance_id or None,
                    detail=detail,
                )
            )
            session.add(
                AuditLog(
                    action="trade.order.permission_revoked",
                    actor="trade_gateway",
                    detail=detail,
                )
            )
    except Exception as exc:  # noqa: BLE001 - 拒绝结果优先，审计失败只告警
        logger.warning("权限拒绝事件落库失败 instance_id=%s: %s", command.instance_id, exc)
    # 回执失败只影响通知，不得让权限拒绝分支抛出并拖垮消费循环。
    reason_text = str(denial.reason or "").strip()
    msg = f"拒绝报单: 权限已撤销（{reason_text}）" if reason_text else "拒绝报单: 权限已撤销"
    await safe_publish_status(
        bus,
        {
            "contract": command.contract,
            "symbol": command.symbol,
            "instance_id": command.instance_id,
            "signal_id": command.signal_id,
            "account_id": command.account_id,
            "idempotency_key": command.idempotency_key,
            "status": "ERROR",
            "error_code": denial.reason_code,
            "code": denial.reason_code,
            "result_code": denial.reason_code,
            "msg": msg,
            "error": reason_text or msg,
        },
        logger,
    )


async def deny_order_by_margin(
    bus: MessageBus,
    command: OrderCommand,
    denial: MarginDenial,
    logger: logging.Logger,
) -> None:
    """R-10 拒绝：不投递 CTP、不占幂等键；写风险事件/审计/策略日志并回 ERROR。

    INV-R10-12：每次拒绝必须同时落 ``risk_events`` 与 ``audit_log``；落库失败
    只告警，拒绝结果不回退（§8.2.9）。
    """
    detail = dict(denial.detail)
    detail.setdefault("instance_id", command.instance_id)
    detail.setdefault("account_id", command.account_id)
    detail.setdefault("contract", command.contract)
    detail.setdefault("signal_id", command.signal_id)
    detail.setdefault("source", ORDER_CHANNEL)
    try:
        async with database.session() as session:
            session.add(
                RiskEvent(
                    rule=denial.error_code,
                    severity=RiskSeverity.HIGH,
                    instance_id=command.instance_id or None,
                    detail=detail,
                )
            )
            session.add(
                AuditLog(
                    action=MARGIN_RISK_AUDIT_ACTION,
                    actor="trade_gateway",
                    detail=detail,
                )
            )
            if command.instance_id:
                session.add(
                    StrategyLog(
                        instance_id=command.instance_id,
                        level="WARNING",
                        message=denial.message,
                    )
                )
    except Exception as exc:  # noqa: BLE001 - 拒绝结果优先，审计失败只告警
        logger.warning("R-10 拒绝事件落库失败 instance_id=%s: %s", command.instance_id, exc)
    try:
        await publish_status(
            bus,
            {
                "contract": command.contract,
                "symbol": command.symbol,
                "instance_id": command.instance_id,
                "signal_id": command.signal_id,
                "account_id": command.account_id,
                "idempotency_key": command.idempotency_key,
                "status": "ERROR",
                "error_code": denial.error_code,
                "code": denial.error_code,
                "result_code": denial.error_code,
                "risk_rule": denial.error_code,
                "risk_detail": detail,
                "msg": denial.message or "风控拒绝报单",
                "error": denial.message or "风控拒绝报单",
            },
        )
    except Exception as exc:  # noqa: BLE001 - 发布失败不得退出订单消费循环
        logger.warning("R-10 拒绝状态发布失败 instance_id=%s: %s", command.instance_id, exc)


async def deny_order_by_quote(
    bus: MessageBus,
    command: OrderCommand,
    denial: ExecutionQuoteDenial,
    logger: logging.Logger,
) -> None:
    """执行行情门拒绝：不下柜台、不占幂等键；写 risk_events/audit_log 并回 ERROR。"""
    detail = dict(denial.detail)
    detail.setdefault("instance_id", command.instance_id)
    detail.setdefault("account_id", command.account_id)
    detail.setdefault("contract", command.contract)
    detail.setdefault("signal_id", command.signal_id)
    detail.setdefault("source", ORDER_CHANNEL)
    try:
        async with database.session() as session:
            session.add(
                RiskEvent(
                    rule=QUOTE_UNAVAILABLE,
                    severity=RiskSeverity.HIGH,
                    instance_id=command.instance_id or None,
                    detail=detail,
                )
            )
            session.add(
                AuditLog(
                    action=QUOTE_AUDIT_ACTION,
                    actor="trade_gateway",
                    detail=detail,
                )
            )
            if command.instance_id and command.instance_id not in ("", "manual"):
                session.add(
                    StrategyLog(
                        instance_id=command.instance_id,
                        level="WARNING",
                        message=denial.message,
                    )
                )
    except Exception as exc:  # noqa: BLE001 - 拒绝结果优先，审计失败只告警
        logger.warning("执行行情拒绝事件落库失败 instance_id=%s: %s", command.instance_id, exc)
    try:
        await publish_status(
            bus,
            {
                "contract": command.contract,
                "symbol": command.symbol,
                "instance_id": command.instance_id,
                "signal_id": command.signal_id,
                "account_id": command.account_id,
                "idempotency_key": command.idempotency_key,
                "status": "ERROR",
                "error_code": denial.reason_code,
                "code": denial.reason_code,
                "result_code": denial.reason_code,
                "risk_rule": denial.reason_code,
                "risk_detail": detail,
                "msg": denial.message or "执行行情不可用，拒绝报单",
                "error": denial.message or "执行行情不可用，拒绝报单",
            },
        )
    except Exception as exc:  # noqa: BLE001 - 发布失败不得退出订单消费循环
        logger.warning("执行行情拒绝状态发布失败 instance_id=%s: %s", command.instance_id, exc)
