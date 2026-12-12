"""outbox 消费入口：订阅 ``trade.order`` / ``trade.order.cancel`` 循环壳。

职责：
- ``consume_orders`` / ``consume_cancels``：订阅、payload 解析/毒消息丢弃、
  读取 outbox 行，然后交给 application 消费主体执行；
- 保持硬切：无 ``outbox_id`` 的旧消息一律丢弃。

边界：本模块不承载门控判定；所有业务编排在 ``outbox_order_execution`` /
``outbox_cancel_execution``，运行时对象（executor/router/bus/logger/回调）
由调用方显式传入。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from ....common.order_dto import OrderCommand
from ...infrastructure.messaging.bus import MessageBus
from ..risk_protection import MarginDenial
from .order_outbox import get as get_outbox
from .outbox_cancel_execution import consume_cancel_outbox
from .outbox_consume_status import CANCEL_COMMAND_TYPE, _outbox_id_from_payload
from .outbox_consumer_support import (
    CANCEL_CHANNEL,
    ORDER_CHANNEL,
    ExecutionQuoteDenial,
    OrderPermissionDenial,
    payload_to_command,
)
from .outbox_order_execution import consume_outbox_order


async def consume_orders(
    executor: object,
    bus: MessageBus,
    logger: object,
    *,
    dry_run: bool = False,
    allowed: Callable[[], bool] | None = None,
    prepare: Callable[[str, int | None], Awaitable[None]] | None = None,
    reserve: Callable[[OrderCommand], Awaitable[bool]] | None = None,
    reject: Callable[[OrderCommand, str, bool], Awaitable[None]] | None = None,
    permission_check: Callable[[OrderCommand], Awaitable[OrderPermissionDenial | None]] | None = None,
    quote_check: Callable[[OrderCommand], Awaitable[ExecutionQuoteDenial | None]] | None = None,
    margin_check: Callable[[OrderCommand], Awaitable[MarginDenial | None]] | None = None,
    ready_check: Callable[[OrderCommand], None] | None = None,
) -> None:
    """订阅 trade.order → 执行 → 结果发 trade.order.status。

    ``permission_check``（F-87）：报单前校验实例/账号 owner 的用户权限；
    返回拒绝原因即不下柜台，写 P0 风险事件/审计并回 ERROR 回执。查库异常
    按 DB 不可用 fail-closed 拒绝（INV-87-3）。

    ``margin_check``（R-10）：权限校验之后、幂等占位之前评估策略
    OPEN 的保证金占用；拒绝不占幂等键（INV-R10-11），写 risk_events/audit_log
    并回 ERROR（含 error_code/risk_rule/risk_detail）。异常按 fail-closed 拒绝。

    ``quote_check``（§10.1）：所有 OPEN（含手工单、未开 R-10 的策略单）
    必须先拿到本账号执行源快照；LIVE 必须是 CTP ``executable``，SIM 必须是
    ``sim_executable``，否则不下柜台、写 ``risk_events(rule=QUOTE_UNAVAILABLE)``
    并回 ERROR。平仓/撤单不依赖行情，不在此拦截。

    ``reserve``（F-82）：下单前按 ``idempotency_key`` 做 DB 原子占位。
    返回 False 表示重复指令——不下发柜台，回执 ``DUPLICATE_ORDER:`` 并写
    风险事件/审计（由占位实现完成）；占位抛异常表示 DB 不可用——fail-closed
    拒绝报单，回执 ``IDEMPOTENCY_STORE_UNAVAILABLE:``。

    ``reject``（F-82 严重级修复）：占位成功但未下发柜台即失败（Router
    未连接/对账失败/账号停用、lock 拒绝、CTP 未就绪、执行器异常）时把
    占位行置 REJECTED，避免 PENDING+无 OrderRef 行永久污染对账。第三个
    参数表示是否已提交到 OrderPort（已提交的异常不得置终态）。

    ``allowed``（遗留可选门控）：F-09 决策 B 起只用于新开仓（OPEN）；
    平仓/撤单等只减仓动作不受它拦截，与 ``_AccountRouter._session_for`` 一致。

    硬切：只接受 ``outbox_id`` 信封并转 ``consume_outbox_order``
    （保持门控顺序并写回 outbox 状态）；无 ``outbox_id`` 的旧消息一律丢弃，
    不再走 legacy 直接执行分支。
    ``ready_check`` 是出口暂态门控（账号未激活/未连接/对账/resync），抛异常
    时 outbox 分支不写终态、等 dispatcher 重发。
    """
    if not dry_run:
        assert hasattr(executor, "execute")
    async for _channel, payload in bus.subscribe(ORDER_CHANNEL):
        try:  # 单条消息异常不得退出消费循环
            try:
                command = payload_to_command(payload)
            except (ValueError, ArithmeticError) as exc:
                logger.warning("指令解析失败，丢弃: %s payload=%s", exc, payload)  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 warning
                continue
            logger.info(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 info
                "执行指令: contract=%s dir=%s offset=%s qty=%s type=%s",
                command.contract,
                command.direction.value,
                command.offset.value,
                command.quantity,
                command.price_type.value,
            )
            if dry_run:
                logger.info("[dry-run] 不下单：%s", command.contract)  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 info
                continue
            outbox_id = _outbox_id_from_payload(payload)
            if outbox_id is None:
                logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
                    "P0 收到无 outbox_id 的旧交易指令（O4-D 已退役 legacy 路径），丢弃不执行 payload=%s",
                    payload,
                )
                continue
            try:
                row = await get_outbox(outbox_id)
            except Exception as exc:  # noqa: BLE001 - 读 outbox 失败属暂态，交由重发
                logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
                    "outbox 行读取失败（本消息丢弃，等重发）outbox_id=%s: %s",
                    outbox_id,
                    exc,
                )
                continue
            if row is None:
                logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
                    "P0 收到 outbox_id 但行不存在，丢弃不猜 outbox_id=%s", outbox_id
                )
                continue
            await consume_outbox_order(
                row=row,
                command=command,
                executor=executor,
                bus=bus,
                logger=logger,
                allowed=allowed,
                prepare=prepare,
                reserve=reserve,
                reject=reject,
                permission_check=permission_check,
                quote_check=quote_check,
                margin_check=margin_check,
                ready_check=ready_check,
            )
        except Exception as exc:
            logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
                "处理交易指令异常（继续消费）: %s", exc, exc_info=True
            )


async def consume_cancels(
    router: object,
    bus: MessageBus,
    logger: object,
    *,
    dry_run: bool = False,
) -> None:
    """订阅 `trade.order.cancel` → 只接受 outbox 信封 → 三件套撤单。

    硬切：无 ``outbox_id`` 的旧消息一律丢弃；``command_type=CANCEL``
    的消息转 ``consume_cancel_outbox``，由 DB 行状态机承载 ack/重试/过期。
    失败/未激活/未对账一律 fail-closed：不调用 CTP，写审计/回执。成功只表示
    撤单请求已下发；订单终态 CANCELLED 由 OnRtnOrder 回报 / ReqQryOrder
    对账投影落库。
    """
    async for channel, payload in bus.subscribe(CANCEL_CHANNEL):
        if channel != CANCEL_CHANNEL:
            continue  # FakeBus 等替身可能把其它频道一并喂入
        raw_account = payload.get("account_id")
        try:
            account_id = int(raw_account) if raw_account not in (None, "") else None
        except (TypeError, ValueError):
            logger.warning("撤单请求账号非法，已拒绝: %s payload=%s", raw_account, payload)  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 warning
            continue
        actor = str(payload.get("actor") or "api")
        reason = str(payload["reason"]) if payload.get("reason") else None

        outbox_id = _outbox_id_from_payload(payload)
        if outbox_id is None:
            logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
                "P0 收到无 outbox_id 的旧撤单指令（O4-D 已退役 legacy 路径），丢弃不执行 payload=%s",
                payload,
            )
            continue
        if str(payload.get("command_type") or "") != CANCEL_COMMAND_TYPE:
            logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
                "P0 撤单消息带 outbox_id 但 command_type 非 CANCEL，丢弃 outbox_id=%s",
                outbox_id,
            )
            continue
        if dry_run:
            logger.info(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 info
                "[dry-run] 不下发撤单 outbox: outbox_id=%s", outbox_id
            )
            continue
        try:
            row = await get_outbox(outbox_id)
        except Exception as exc:  # noqa: BLE001 - 读行失败属暂态，等重发
            logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
                "撤单 outbox 行读取失败（本消息丢弃，等重发）outbox_id=%s: %s",
                outbox_id,
                exc,
            )
            continue
        if row is None:
            logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
                "P0 收到撤单 outbox_id 但行不存在，丢弃不猜 outbox_id=%s",
                outbox_id,
            )
            continue
        # 一般项 #2（防误路由）：payload.command_type 可伪造/与 DB 行不一致，
        # 读到行后必须以 DB ``command_type`` 为准；ORDER 行进入撤单分支会被
        # ``consume_cancel_outbox`` 误置 REJECTED，故按毒消息丢弃，不改行状态。
        if str(row.command_type or "") != CANCEL_COMMAND_TYPE:
            logger.error(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 error
                "P0 撤单消息 outbox 行 command_type 非 CANCEL，丢弃不执行 outbox_id=%s row_command_type=%s",
                outbox_id,
                row.command_type,
            )
            continue
        if account_id is None:
            logger.warning(  # type: ignore[attr-defined]  # logger 以 object 形参传入，mypy 静态看不到日志方法 warning
                "撤单 outbox 缺少 account_id，已拒绝 outbox_id=%s", outbox_id
            )
            continue
        await consume_cancel_outbox(
            row=row,
            router=router,
            bus=bus,
            logger=logger,
            account_id=int(account_id),
            actor=actor,
            reason=reason,
        )
