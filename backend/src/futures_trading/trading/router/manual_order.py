"""手动下单 API（P0 鉴权/审计 + O4-D 强制 outbox）：前端工作台 → order_outbox → trade_gateway。

风控口径（用户选定「人工优先」）：只过基础校验（合约注册/方向/开平/
手数/限价），**不过策略风控**（ATR 止损是策略逻辑，不该绑住人工——
紧急时人工要能自己决定）；全量记 audit_log（P0：actor=当前登录用户）
并与 outbox 行同一事务提交，**不 direct publish**。

O4-D 硬切：手动单只接受 ``offset=OPEN``。``CLOSE/CLOSE_TODAY/CLOSE_YESTERDAY``
在任何 audit/outbox/快照读取之前一律 409 ``LEGACY_CLOSE_DISABLED``，引导走
F-10 ``POST /api/trading/close-tasks``（多腿顺序/重试/幂等由任务表承载）。

O4-B：``client_request_id`` 对手动 OPEN 单腿永远生效
（docs/agents/order-outbox-design.md §24）。命中既有行时返回既有
``outbox_id``、``duplicate=true``，不新建行；同 id 但参数指纹不一致 →
409 ``CLIENT_REQUEST_ID_CONFLICT``（不写 audit/outbox）。不传该字段时
每次仍是新 signal/新单。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import NAMESPACE_URL, uuid4, uuid5

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ...common.account_environment import ENVIRONMENT_SIM, normalize_environment
from ...common.instrument_registry import get_instrument
from ...common.order_dto import OrderCommand
from ...common.settings import settings
from ...common.types import Price, Quantity
from ..application.account import effective_environment, environment_warning
from ..application.execution import order_outbox as outbox_service
from ..application.execution.lock_guard import (
    LockedPositionError,
    ensure_no_locked_position,
)
from ..domain.model.order import Direction, Offset, PriceType
from ..infrastructure.messaging.bus_order_port import command_to_payload
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import AuditLog, OrderOutbox, TradeAccount
from .auth import CurrentUser

router = APIRouter(prefix="/api/trading", tags=["trading-manual"])
logger = logging.getLogger(__name__)


class ManualOrderIn(BaseModel):
    # P2-02：account_id 必填——不再隐式落到“当前激活账号”，避免管理员/多账号
    # 场景把单下到非预期账号。普通用户必须归属自己，admin 必须显式指定且存在。
    account_id: int = Field(gt=0, description="交易账号（必填；普通用户须归属自己）")
    contract: str = Field(min_length=1, max_length=32, description="合约代码，如 rb2701")
    direction: str = Field(pattern="^(LONG|SHORT)$")
    offset: str = Field(
        default="OPEN",
        pattern="^(OPEN|CLOSE|CLOSE_TODAY|CLOSE_YESTERDAY)$",
        description="O4-D 起只允许 OPEN；平仓请走 /api/trading/close-tasks",
    )
    quantity: int = Field(gt=0, le=1000)
    price_type: str = Field(default="LIMIT", pattern="^(LIMIT|MARKET)$")
    limit_price: Decimal | None = None
    stop_loss_price: Decimal | None = Field(default=None, gt=0)
    take_profit_price: Decimal | None = Field(default=None, gt=0)
    trailing_mode: str = Field(default="NONE", pattern="^(NONE|TICKS|PERCENT)$")
    trail_distance: Decimal | None = Field(default=None, gt=0)
    # O4-B：客户端在“打开确认框”时生成，双击/网络重试幂等（String(64)）。
    client_request_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        description="客户端请求幂等键（手动 OPEN 单腿生效；双击/网络重试幂等）",
    )


def _is_admin(user: CurrentUser) -> bool:
    return getattr(user, "role", None) == "admin"


async def _load_order_account(user: CurrentUser, account_id: int) -> TradeAccount:
    """校验下单账号归属（P2-02）：普通用户必须自有，admin 只要求账号存在。

    越权与不存在统一 404，避免泄露他人账号是否存在。
    """
    async with database.session() as session:
        row = await session.get(TradeAccount, int(account_id))
    if row is None or (
        not _is_admin(user) and int(row.owner_id or 0) != int(getattr(user, "id", 0) or 0)
    ):
        raise HTTPException(status_code=404, detail=f"交易账号 {account_id} 不存在")
    return row


def _environment_context(
    row: TradeAccount,
) -> tuple[str | None, str | None, str | None, str | None, int | None]:
    """受理时账号环境快照（INV-87-15 放行审计）。

    返回 (原始值, effective_environment, environment_warning, live_check, owner_id)。
    ``live_check`` 是快照语义（本单按 LIVE 是否要求 live_enabled），不代表已通过；
    出口仍会重新读库判定。
    """
    raw = normalize_environment(row.environment)
    effective = effective_environment(raw)
    warning = environment_warning(raw, row.broker_id)
    live_check = "SIM_NOT_REQUIRED" if effective == ENVIRONMENT_SIM else "LIVE_REQUIRED"
    return raw, effective, warning, live_check, row.owner_id


def _queued_outbox_response(
    *,
    payload: ManualOrderIn,
    symbol: str,
    signal_id: str | None,
    offset: str,
    quantity: str,
    plans: list[dict[str, str]],
    outbox_ids: list[str],
    batch_id: str | None,
    duplicate: bool,
) -> dict[str, Any]:
    """outbox 受理响应（首次与幂等命中同构，命中时 ``duplicate=true``）。"""
    return {
        "accepted": True,
        "contract": payload.contract,
        "symbol": symbol,
        "direction": payload.direction,
        "offset": offset,
        "quantity": quantity,
        "signal_id": signal_id,
        "plans": plans,
        "queued": True,
        "outbox_ids": outbox_ids,
        "batch_id": batch_id,
        "state": "QUEUED",
        "duplicate": duplicate,
        "note": (
            "重复请求已合并，未重复下单"
            if duplicate
            else "已入队，等待交易出口受理；执行结果见 orders / trade.order.status"
        ),
    }


def _client_request_conflict(
    existing_payload: dict[str, Any], requested_payload: dict[str, Any]
) -> HTTPException:
    """409 参数冲突（只给差异字段名，不回显金额细节）。"""
    diff = outbox_service.fingerprint_diff_fields(existing_payload, requested_payload)
    suffix = f"（差异字段: {', '.join(diff)}）" if diff else ""
    return HTTPException(
        status_code=409,
        detail=(
            f"CLIENT_REQUEST_ID_CONFLICT: 同一 client_request_id 的请求参数不一致{suffix}；"
            "本次未下单，请使用新的 client_request_id 重试"
        ),
    )


def _dedup_audit_detail(
    *,
    client_request_id: str,
    account_id: int,
    existing: OrderOutbox,
) -> dict[str, Any]:
    """幂等命中审计：只记录“已合并”，不复用新建下单的语义字段。"""
    return {
        "result": "deduplicated",
        "client_request_id": client_request_id,
        "outbox_id": existing.outbox_id,
        "signal_id": existing.signal_id,
        "account_id": account_id,
        "contract": existing.contract,
        "direction": existing.direction,
        "offset": existing.offset,
        "quantity": format(Decimal(existing.quantity).normalize(), "f"),
        "batch_id": existing.batch_id,
    }


async def _write_deduplicated_audit(
    *, user: CurrentUser, detail: dict[str, Any]
) -> None:
    """幂等命中审计独立落库；失败只告警——重复请求的结论不能被审计故障改写。"""
    try:
        async with database.session() as session:
            session.add(
                AuditLog(action="manual_order", actor=user.username, detail=detail)
            )
    except Exception as exc:  # noqa: BLE001 - 审计失败不得把已成功的重复请求变成 5xx
        logger.warning(
            "手动单重复请求审计写入失败 client_request_id=%s: %s",
            detail.get("client_request_id"),
            exc,
        )


@router.post("/orders")
async def place_manual_order(payload: ManualOrderIn, user: CurrentUser) -> dict[str, Any]:
    """受理手动下单并投递到交易出口（不直接碰 CTP——单一出口原则）。"""
    # 1) 基础校验（人工优先：不过策略风控）
    symbol = "".join(ch for ch in payload.contract if not ch.isdigit())
    try:
        instrument = get_instrument(symbol)
    except Exception as exc:  # noqa: BLE001  # 注册表查不到 → 400
        raise HTTPException(status_code=400, detail=f"未知合约: {payload.contract}（{exc}）") from exc
    if payload.price_type == "LIMIT" and payload.limit_price is None:
        raise HTTPException(status_code=400, detail="限价单必须提供 limit_price")
    if payload.price_type == "MARKET" and payload.limit_price is not None:
        raise HTTPException(status_code=400, detail="市价单不带限价（由出口侧按对手价转换）")

    # 1.5) P2-02：账号必须显式指定；普通用户自有、admin 只校验存在。
    account = await _load_order_account(user, payload.account_id)
    account_id = int(account.id)

    # 1.55) O4-D 硬切：旧同步 CLOSE 已退役，必须在任何 audit/outbox
    #       以及持仓快照读取之前拒绝，保证零副作用。
    if payload.offset != "OPEN":
        raise HTTPException(
            status_code=409,
            detail=(
                "LEGACY_CLOSE_DISABLED: 旧同步平仓已停用；"
                "请使用 /api/trading/close-tasks（F-10 人工平仓任务）"
            ),
        )

    if payload.trailing_mode != "NONE":
        if payload.stop_loss_price is None:
            raise HTTPException(status_code=422, detail="移动止损必须同时设置初始止损价")
        if payload.trail_distance is None:
            raise HTTPException(status_code=422, detail="移动止损必须设置 trail_distance")

    direction = Direction(payload.direction)

    # 1.6) 决策 B：应用层禁止锁仓——已有反向持仓时拒绝反向开仓。
    try:
        await ensure_no_locked_position(
            account_id=account_id,
            contract=payload.contract,
            direction=payload.direction,
            offset=payload.offset,
        )
    except LockedPositionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    # O4-D：手动单只接受 OPEN（平仓已 409），计划恒为单腿。保留列表形态以
    # 便在合约/业务变化时逐腿入队，绝不静默丢单。
    plans: list[tuple[Offset, Decimal]] = [
        (Offset(payload.offset), Decimal(payload.quantity))
    ]

    # 人工单每次唯一：幂等键含 signal_id；若为 None，同合约同方向同开平
    # 的第二笔人工单会与第一笔撞键并被出口丢弃（实盘/仿真都会踩）。
    # P0-1：orders.signal_id 是 varchar(32)，完整 UUID hex 会到 39 字符，
    # 导致整个提交投影 INSERT 失败（三字段/挂单状态全丢）。截断到 24 hex
    # 后为 31 字符，仍在 32 上限内，碰撞概率可忽略。
    signal_id = f"manual-{uuid4().hex[:24]}"

    # B-014：受理时的账号环境快照，写入放行审计（出口仍按当前库值重判）。
    (
        account_environment,
        effective_environment_value,
        environment_warning_value,
        live_check,
        account_owner_id,
    ) = _environment_context(account)

    # 3) 构造指令（纯内存；两种投递路径共用同一 command，防止 payload 与行
    #    字段各算一份）。开关关闭时投递顺序/返回值与旧实现保持一致。
    commands: list[tuple[Offset, Decimal, OrderCommand]] = []
    for offset, lots in plans:
        commands.append(
            (
                offset,
                lots,
                OrderCommand(
                    instance_id="manual",
                    contract=payload.contract,
                    symbol=instrument.symbol,
                    direction=direction,
                    offset=offset,
                    quantity=Quantity(lots),
                    price_type=PriceType(payload.price_type),
                    limit_price=Price(payload.limit_price) if payload.limit_price is not None else None,
                    signal_id=signal_id,
                    account_id=account_id,
                    stop_loss_price=Price(payload.stop_loss_price) if payload.stop_loss_price is not None else None,
                    take_profit_price=(
                        Price(payload.take_profit_price)
                        if payload.take_profit_price is not None
                        else None
                    ),
                    trailing_mode=payload.trailing_mode,
                    trail_distance=payload.trail_distance,
                ),
            )
        )

    audit_detail: dict[str, Any] = {
        "contract": payload.contract,
        "symbol": instrument.symbol,
        "direction": payload.direction,
        "offset": payload.offset,
        "quantity": str(payload.quantity),
        "price_type": payload.price_type,
        "limit_price": str(payload.limit_price) if payload.limit_price is not None else None,
        "signal_id": signal_id,
        "account_id": account_id,
        "owner_id": account_owner_id,
        # B-014 / INV-87-15：环境判定依据可追溯（出口以当前库值为准）。
        "account_environment": account_environment,
        "effective_environment": effective_environment_value,
        "environment_warning": environment_warning_value,
        "live_check": live_check,
        "stop_loss_price": (
            str(payload.stop_loss_price) if payload.stop_loss_price is not None else None
        ),
        "take_profit_price": (
            str(payload.take_profit_price) if payload.take_profit_price is not None else None
        ),
        "trailing_mode": payload.trailing_mode,
        "trail_distance": (
            str(payload.trail_distance) if payload.trail_distance is not None else None
        ),
        # O4-D：手动单恒走 outbox，审计与行同事务（INV-O1）。
        "plans": [[offset.value, format(lots.normalize(), "f")] for offset, lots in plans],
        "delivery": "outbox",
    }

    # O4-B：手动 OPEN 单腿永远参与 client_request_id 幂等。
    client_request_id = payload.client_request_id or None

    if len(commands) != 1:
        # 防守分支：当前 OPEN 计划恒为单腿。若未来出现多腿 OPEN，逐腿写
        # outbox（同一 batch、独立幂等键），绝不静默丢单；多腿不共用
        # client_request_id（其全局唯一，只适用于单腿）。
        now = datetime.now(UTC)
        batch_id = str(uuid5(NAMESPACE_URL, signal_id))
        outbox_ids: list[str] = []
        try:
            async with database.session() as session:
                for leg_no, (_offset, _lots, command) in enumerate(commands):
                    row = await outbox_service.enqueue(
                        outbox_id=str(uuid4()),
                        source="MANUAL",
                        account_id=account_id,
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
                        signal_id=signal_id,
                        batch_id=batch_id,
                        leg_no=leg_no,
                        leg_count=len(commands),
                        now=now,
                        session=session,
                    )
                    outbox_ids.append(row.outbox_id)
                session.add(
                    AuditLog(
                        action="manual_order",
                        actor=user.username,
                        detail={
                            **audit_detail,
                            "outbox_id": outbox_ids[0],
                            "outbox_ids": outbox_ids,
                            "batch_id": batch_id,
                        },
                    )
                )
        except Exception as exc:  # noqa: BLE001 - 入队失败必须 fail-closed
            logger.error(
                "手动单多腿 outbox 入队失败，事务已回滚 account_id=%s signal_id=%s: %s",
                account_id,
                signal_id,
                exc,
            )
            raise HTTPException(
                status_code=503,
                detail="OUTBOX_UNAVAILABLE: 指令排队失败，本次未下单，请稍后重试",
            ) from exc
        return _queued_outbox_response(
            payload=payload,
            symbol=instrument.symbol,
            signal_id=signal_id,
            offset=payload.offset,
            quantity=str(payload.quantity),
            plans=[
                {"offset": offset.value, "quantity": format(lots.normalize(), "f")}
                for offset, lots, _command in commands
            ],
            outbox_ids=outbox_ids,
            batch_id=batch_id,
            duplicate=False,
        )

    outbox_id = str(uuid4())
    audit_detail["outbox_id"] = outbox_id
    _offset, _lots, command = commands[0]
    requested_payload = command_to_payload(command)  # type: ignore[arg-type]

    # O4-B §24.4 第 1 步：同一事务外先查既有行，命中则直接返回，不新建、
    # 不 publish（并发窗口由下方 enqueue 唯一索引兜底）。
    if client_request_id is not None:
        async with database.session() as session:
            existing = await outbox_service.get_by_client_request_id(
                session, client_request_id
            )
        if existing is not None:
            if outbox_service.request_fingerprint(
                existing.payload
            ) != outbox_service.request_fingerprint(requested_payload):
                raise _client_request_conflict(existing.payload, requested_payload)
            dedup_detail = _dedup_audit_detail(
                client_request_id=client_request_id,
                account_id=account_id,
                existing=existing,
            )
            await _write_deduplicated_audit(user=user, detail=dedup_detail)
            return _queued_outbox_response(
                payload=payload,
                symbol=instrument.symbol,
                signal_id=existing.signal_id,
                offset=existing.offset,
                quantity=format(Decimal(existing.quantity).normalize(), "f"),
                plans=[
                    {
                        "offset": existing.offset,
                        "quantity": format(Decimal(existing.quantity).normalize(), "f"),
                    }
                ],
                outbox_ids=[existing.outbox_id],
                batch_id=existing.batch_id,
                duplicate=True,
            )

    now = datetime.now(UTC)
    duplicate = False
    try:
        async with database.session() as session:
            row = await outbox_service.enqueue(
                outbox_id=outbox_id,
                source="MANUAL",
                account_id=account_id,
                instance_id="manual",
                idempotency_key=command.idempotency_key,
                contract=command.contract,
                symbol=command.symbol,
                direction=str(command.direction),
                offset=str(command.offset),
                quantity=command.quantity,
                payload=requested_payload,
                expires_at=now + timedelta(seconds=settings.outbox_manual_ttl_seconds),
                signal_id=signal_id,
                client_request_id=client_request_id,
                now=now,
                session=session,
            )
            # 并发兜底：另一请求先插入同一 client_request_id 时 enqueue 返回
            # 既有行（outbox_id 不是本次生成值）。参数一致 → 记 dedup 审计；
            # 不一致 → 409，事务回滚（无 audit、无新 outbox 行）。
            duplicate = (
                client_request_id is not None and row.outbox_id != outbox_id
            )
            if duplicate:
                assert client_request_id is not None
                if outbox_service.request_fingerprint(
                    row.payload
                ) != outbox_service.request_fingerprint(requested_payload):
                    raise _client_request_conflict(row.payload, requested_payload)
                session.add(
                    AuditLog(
                        action="manual_order",
                        actor=user.username,
                        detail=_dedup_audit_detail(
                            client_request_id=client_request_id,
                            account_id=account_id,
                            existing=row,
                        ),
                    )
                )
            else:
                session.add(
                    AuditLog(
                        action="manual_order",
                        actor=user.username,
                        detail=audit_detail,
                    )
                )
            # 交接约定：必须使用 enqueue 返回行的 outbox_id（幂等冲突时
            # 可能是既有行），不得复用本次新生成值。
            queued_row = row
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - 入队失败必须 fail-closed，禁止未下单返回成功
        logger.error(
            "手动单 outbox 入队失败，事务已回滚 account_id=%s signal_id=%s: %s",
            account_id,
            signal_id,
            exc,
        )
        raise HTTPException(
            status_code=503,
            detail="OUTBOX_UNAVAILABLE: 指令排队失败，本次未下单，请稍后重试",
        ) from exc
    if duplicate:
        # 并发命中既有行：响应以既有行为准（signal_id/batch_id 均为其值）。
        return _queued_outbox_response(
            payload=payload,
            symbol=instrument.symbol,
            signal_id=queued_row.signal_id,
            offset=queued_row.offset,
            quantity=format(Decimal(queued_row.quantity).normalize(), "f"),
            plans=[
                {
                    "offset": queued_row.offset,
                    "quantity": format(Decimal(queued_row.quantity).normalize(), "f"),
                }
            ],
            outbox_ids=[queued_row.outbox_id],
            batch_id=queued_row.batch_id,
            duplicate=True,
        )
    # 交接约定：outbox_id 以 enqueue 返回行为准；其余响应字段沿用本次请求。
    return _queued_outbox_response(
        payload=payload,
        symbol=instrument.symbol,
        signal_id=signal_id,
        offset=commands[0][0].value,
        quantity=format(commands[0][1].normalize(), "f"),
        plans=[
            {
                "offset": commands[0][0].value,
                "quantity": format(commands[0][1].normalize(), "f"),
            }
        ],
        outbox_ids=[queued_row.outbox_id],
        batch_id=None,
        duplicate=False,
    )
