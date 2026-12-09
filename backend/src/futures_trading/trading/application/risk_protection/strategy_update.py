"""策略侧更新自身保护单（G-01-E3-C3）。

R-08：只允许策略实例更新**本实例自身且仍 ARMED** 的单腿触发价/数量；
定位键唯一性只按 ARMED 行判定，历史终态不参与歧义；数量强制不超过父单
剩余可保护量。拒绝证据写 ``risk_events`` 并按原因 60s 节流，绝不断策略 bar。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from futures_trading.common.risk_severity import RiskSeverity

from ....common.errors import ValidationError
from ...infrastructure.persistence.database import database
from ...infrastructure.persistence.models import AuditLog, ProtectiveOrder, RiskEvent
from .closed import protective_parent_remaining
from .models import (
    KINDS,
    ProtectiveError,
    _normalize_contract,
    _trigger_when,
    _validate,
    _view,
)
from .query import _require_position_and_price

logger = logging.getLogger(__name__)

# R-08：策略侧更新自身 ARMED 保护单（内部程序入口）。拒绝证据写 risk_events，
# 同一 (instance_id, reason_code, symbol, kind) 60s 内只写一条，避免每根 bar 刷屏；
# 身份不一致是内部不变量破坏，用 P0，其余业务拒绝 P1。
PROTECTIVE_STRATEGY_UPDATE_RULE = "PROTECTIVE_STRATEGY_UPDATE"
PROTECTIVE_STRATEGY_UPDATE_THROTTLE_SECONDS = 60.0
PROTECTIVE_STRATEGY_IDENTITY_MISMATCH = "PROTECTIVE_STRATEGY_IDENTITY_MISMATCH"


def _strategy_update_error(
    status_code: int, code: str, message: str, **context: Any
) -> ProtectiveError:
    return ProtectiveError(status_code, code, message, **context)


async def update_strategy_protective_order(
    *,
    instance_id: str,
    account_id: int,
    contract: str,
    symbol: str,
    kind: str,
    trigger_price: Decimal | None = None,
    quantity: Decimal | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """R-08：策略侧更新**本实例自身**且仍 ARMED 的保护单（内部专用）。

    身份（``instance_id``/``account_id``）与合约由父进程从实例冻结快照注入，
    绝不信任用户代码回传；定位键
    ``(instance_id, account_id, contract, symbol, kind)`` 唯一性只按 **ARMED**
    行判定：同键 0 行 → 404 不泄露他人单；同键有历史终态行但 ARMED 0 行 →
    ``PROTECTIVE_NOT_ARMED``（附带本实例状态）；ARMED 恰 1 行 → 更新；
    ARMED 多行 → 409 不自动选。历史 ``CANCELLED/FILLED`` 行不参与歧义判定。

    只允许改触发价/数量；不可改 kind/方向/合约/OCO 组/归属。数量强制
    ``≤ protective_parent_remaining``，无法可信计算时拒绝数量更新。成功写
    ``protective.update`` 审计（``detail.source="strategy"``、actor=instance_id、
    before/after/changed）；同值更新也写一条 ``changed=false``，但不改行状态。
    """
    instance = str(instance_id or "").strip()
    if not instance:
        raise _strategy_update_error(
            409,
            "PROTECTIVE_STRATEGY_UPDATE_NO_INSTANCE",
            "策略实例标识缺失，拒绝更新保护单",
        )
    if account_id is None:
        raise _strategy_update_error(
            409,
            "PROTECTIVE_STRATEGY_UPDATE_NO_ACCOUNT",
            "策略实例未绑定交易账号，拒绝更新保护单",
        )
    normalized_kind = str(kind or "").strip().upper()
    if normalized_kind not in KINDS:
        raise _strategy_update_error(
            422,
            "PROTECTIVE_KIND_INVALID",
            f"kind 只支持 {KINDS}",
            kind=kind,
        )
    normalized_contract = _normalize_contract(contract)
    normalized_symbol = str(symbol or "").strip()
    if not normalized_contract or not normalized_symbol:
        raise _strategy_update_error(
            409,
            "NO_POSITION",
            "策略实例缺少合约/品种归属，拒绝更新保护单",
            contract=contract,
            symbol=symbol,
        )
    if trigger_price is None and quantity is None:
        raise ValidationError("至少需要 trigger_price 或 quantity")
    if trigger_price is not None:
        trigger_price = Decimal(str(trigger_price))
        if not trigger_price.is_finite() or trigger_price <= 0:
            raise _strategy_update_error(
                422,
                "PROTECTIVE_TRIGGER_PRICE_INVALID",
                "trigger_price 必须为正数",
                protective_kind=normalized_kind,
            )
    if quantity is not None:
        quantity = Decimal(str(quantity))
        if (
            not quantity.is_finite()
            or quantity <= 0
            or quantity != quantity.to_integral_value()
        ):
            raise _strategy_update_error(
                422,
                "PROTECTIVE_QUANTITY_INVALID",
                "quantity 必须为正整数",
                protective_kind=normalized_kind,
            )

    async with database.session() as session:
        # P0：先按同键取全部行（含历史终态）并加行锁；不可在 SQL 里直接筛
        # ARMED 后再判 0/多张——正常多轮开平仓后同键会累积 N 张
        # CANCELLED/FILLED，若按全量行判多张会误报 AMBIGUOUS，R-08 失效。
        all_rows = list(
            (
                await session.execute(
                    select(ProtectiveOrder)
                    .where(
                        ProtectiveOrder.instance_id == instance,
                        ProtectiveOrder.account_id == int(account_id),
                        ProtectiveOrder.contract == normalized_contract,
                        ProtectiveOrder.symbol == normalized_symbol,
                        ProtectiveOrder.kind == normalized_kind,
                    )
                    .order_by(ProtectiveOrder.id)
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        if not all_rows:
            raise _strategy_update_error(
                404,
                "PROTECTIVE_STRATEGY_UPDATE_NOT_FOUND",
                "未找到本实例可更新的 ARMED 保护单",
                instance_id=instance,
                account_id=account_id,
                contract=normalized_contract,
                symbol=normalized_symbol,
                kind=normalized_kind,
            )
        armed_rows = [row for row in all_rows if row.status == "ARMED"]
        if not armed_rows:
            # 查询已强制 instance+account，同键历史行都是本实例自己的单；
            # 只回传本实例状态，不泄露他人单。
            statuses = sorted({str(row.status) for row in all_rows})
            raise _strategy_update_error(
                409,
                "PROTECTIVE_NOT_ARMED",
                f"本实例保护单状态 {','.join(statuses)} 不能修改（仅 ARMED 可编辑）",
                instance_id=instance,
                account_id=account_id,
                contract=normalized_contract,
                symbol=normalized_symbol,
                kind=normalized_kind,
                status=statuses[0] if len(statuses) == 1 else ",".join(statuses),
                statuses=statuses,
            )
        if len(armed_rows) > 1:
            raise _strategy_update_error(
                409,
                "PROTECTIVE_STRATEGY_UPDATE_AMBIGUOUS",
                "同品种同类型存在多张 ARMED 策略保护单，无法唯一确定更新目标",
                instance_id=instance,
                account_id=account_id,
                contract=normalized_contract,
                symbol=normalized_symbol,
                kind=normalized_kind,
                protective_ids=[row.protective_id for row in armed_rows],
            )
        row = armed_rows[0]
        # 查询条件已强制 instance+account；此处再断言一次，命中说明内部不变量
        # 被破坏（不得静默更新他人单）。
        if int(row.account_id) != int(account_id) or str(row.instance_id or "") != instance:
            raise _strategy_update_error(
                409,
                PROTECTIVE_STRATEGY_IDENTITY_MISMATCH,
                "保护单归属与策略实例不一致，拒绝更新",
                instance_id=instance,
                account_id=account_id,
                protective_id=row.protective_id,
            )
        if row.trailing_mode != "NONE":
            raise _strategy_update_error(
                409,
                "TRAILING_LEGACY_READONLY",
                "该保护单使用已下线的移动止损，只可查看或撤销，不能再修改",
                protective_id=row.protective_id,
            )

        before_price = Decimal(row.trigger_price)
        before_quantity = Decimal(row.quantity)
        next_price = before_price if trigger_price is None else trigger_price
        next_quantity = before_quantity if quantity is None else quantity
        _validate(
            position_direction=row.position_direction,
            kind=row.kind,
            trigger_price=next_price,
            quantity=next_quantity,
            trailing_mode=row.trailing_mode,
            trail_distance=row.trail_distance,
        )
        if trigger_price is not None:
            await _require_position_and_price(
                session,
                account_id=int(row.account_id),
                contract=_normalize_contract(row.contract),
                symbol=row.symbol
                or "".join(ch for ch in row.contract if not ch.isdigit()),
                position_direction=row.position_direction,
                kind=row.kind,
                trigger_price=trigger_price,
            )
        if quantity is not None:
            remaining, remaining_reason = await protective_parent_remaining(
                row.protective_id,
                row.parent_order_id,
                db_session=session,
            )
            if remaining is None:
                raise _strategy_update_error(
                    409,
                    "PROTECTIVE_QUANTITY_UNAVAILABLE",
                    f"无法确认父单剩余可保护量，拒绝数量更新（{remaining_reason}）",
                    protective_id=row.protective_id,
                )
            if quantity > remaining:
                raise _strategy_update_error(
                    409,
                    "PROTECTIVE_QUANTITY_EXCEEDS_REMAINING",
                    f"保护单数量 {quantity} 超过父单剩余可保护量 {remaining}",
                    protective_id=row.protective_id,
                    remaining=str(remaining),
                )

        changed = before_price != next_price or before_quantity != next_quantity
        if changed:
            row.trigger_price = next_price
            row.quantity = next_quantity
            row.trigger_when = _trigger_when(row.position_direction, row.kind)
            row.updated_at = datetime.now(UTC)
        session.add(
            AuditLog(
                action="protective.update",
                actor=instance,
                detail={
                    "source": "strategy",
                    "strategy_instance_id": instance,
                    "protective_id": row.protective_id,
                    "account_id": int(row.account_id),
                    "contract": row.contract,
                    "kind": row.kind,
                    "before_trigger_price": str(before_price),
                    "after_trigger_price": str(next_price),
                    "before_quantity": str(before_quantity),
                    "after_quantity": str(next_quantity),
                    "changed": changed,
                    "reason": str(reason or ""),
                },
            )
        )
        await session.flush()
        result = _view(row)
        result["changed"] = changed
        return result


async def record_strategy_protective_update_rejection(
    *,
    instance_id: str,
    account_id: int | None,
    reason_code: str,
    symbol: str,
    kind: str,
    contract: str | None = None,
    protective_id: str | None = None,
    severity: RiskSeverity = RiskSeverity.HIGH,
) -> None:
    """写策略保护单更新拒绝的 RiskEvent（同原因 60s 节流，失败不拖垮 bar）。

    使用独立会话提交：调用方的保护单事务已回滚，拒绝证据仍必须留下。任何
    写库异常只记录日志，绝不向策略执行链路抛出。
    """
    if not instance_id or not reason_code:
        return
    sid = str(instance_id)
    code = str(reason_code)
    symbol_text = str(symbol or "")
    kind_text = str(kind or "")
    detail = {
        "reason_code": code,
        "symbol": symbol_text,
        "kind": kind_text,
        "account_id": account_id,
        "contract": contract,
        "protective_id": protective_id,
    }
    try:
        async with database.session() as session:
            since = datetime.now(UTC) - timedelta(
                seconds=PROTECTIVE_STRATEGY_UPDATE_THROTTLE_SECONDS
            )
            existing = await session.execute(
                select(RiskEvent.id)
                .where(
                    RiskEvent.rule == PROTECTIVE_STRATEGY_UPDATE_RULE,
                    RiskEvent.instance_id == sid,
                    RiskEvent.created_at >= since,
                    RiskEvent.detail["reason_code"].astext == code,
                    RiskEvent.detail["symbol"].astext == symbol_text,
                    RiskEvent.detail["kind"].astext == kind_text,
                )
                .limit(1)
            )
            if existing.first() is not None:
                return
            session.add(
                RiskEvent(
                    rule=PROTECTIVE_STRATEGY_UPDATE_RULE,
                    severity=severity,
                    instance_id=sid,
                    detail=detail,
                )
            )
    except Exception as exc:  # noqa: BLE001 - 拒绝证据写入失败不得拖垮策略 bar
        logger.warning(
            "策略保护单更新拒绝 RiskEvent 写入失败（instance=%s code=%s）：%s",
            sid,
            code,
            exc,
        )
