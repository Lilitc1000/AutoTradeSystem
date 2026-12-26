"""重启恢复的 intent 收敛与 ownership/柜台一致性检查。

重启时不允许“复活”未执行的 PENDING intent，也不允许把已提交但状态未知的
订单当成没发生：

- **PENDING**（尚未下发柜台）→ 直接 ``CANCELLED/RESTART_DROPPED``，写审计
  与风险事件；重启后不重放、不重建。
- **EXECUTING/UNKNOWN**（可能已到柜台）→ 查本地订单投影与关联成交：
  - 全部订单终态且累计成交量达到 intent 数量 → ``EXECUTED``；
  - 全部拒单 → ``REJECTED``；部分成交后撤单/其它终态 → ``CANCELLED``；
  - 仍有活动订单/本地订单缺失/无 order_id → 保持 ``UNKNOWN``，向
    trade_gateway 发撤单请求（若有 order_id），并把实例留在恢复保护期
    （只减仓），**绝不重复开平仓**。
- **ownership 一致性**：启动/恢复期必须与柜台持仓快照一致，SIM 与 LIVE
  同一口径（C5 P0，SIM 不因非实盘跳过）；快照不可用、数量不一致都视为
  不一致 → 只减仓，等待周期重试或人工确认。

本模块只做 DB/快照读与显式状态收敛，不启动运行时、不发新单。撤单路径：

- 硬切：撤单在同一事务写 CANCEL outbox，提交后由 dispatcher 投递
  （事务回滚则撤单不落，INV-O4A-7/C13）；不再 direct publish
  ``trade.order.cancel``。
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import or_

from futures_trading.common.risk_severity import RiskSeverity

from ....infrastructure.persistence.models import (
    AuditLog,
    Order,
    RiskEvent,
    StrategyOrderIntent,
    StrategyPositionOwnership,
)
from ...execution import (
    CANCELLED_RESTART_DROPPED,
    SNAPSHOT_OK,
    BrokerPositionSnapshot,
    CancelTargetUnavailableError,
    DerivedPosition,
    cancel_active_strategy_outbox,
    enqueue_cancel,
    read_broker_positions,
)
from ..intent import INTENT_ACTIVE_STATUSES
from .strategy_live_store import (
    ACTIVE_OWNERSHIP_INDEX,
    AUDIT_OWNERSHIP_CONFLICT,
    RESERVATION_RELEASE_REASON,
    RISK_OWNERSHIP_CONFLICT,
)

logger = logging.getLogger(__name__)

RESTART_DROP_REASON = "RESTART_DROPPED"
RESTART_RECOVERY_REASON = "RESTART_RECOVERY"
AUDIT_INTENT_RECOVERY = "strategy.intent_recovery"
AUDIT_RECOVERY_CONSISTENCY = "strategy.recovery_consistency"
RISK_RECOVERY_UNKNOWN = "INTENT_RECOVERY_UNKNOWN"
RISK_RECOVERY_INCONSISTENT = "RECOVERY_OWNERSHIP_INCONSISTENT"

_TERMINAL_ORDER_STATUSES = frozenset({"FILLED", "CANCELLED", "REJECTED"})


@dataclass(frozen=True)
class OrderRecoveryState:
    """恢复时读取的订单投影（只取判断所需字段）。"""

    order_id: str
    status: str
    quantity: Decimal
    filled: Decimal

    @property
    def terminal(self) -> bool:
        return str(self.status).upper() in _TERMINAL_ORDER_STATUSES


@dataclass(frozen=True)
class IntentRecoveryDecision:
    """单个活动 intent 的收敛结论（纯数据，可单测）。

    ``filled`` 是订单累计成交量：OPEN 成交后重启用它重建/校正 ownership
    （柜台有仓但本地归属缺失，C5 P0）；CLOSE 成交后用它回减归属。
    """

    intent_id: str
    status: str
    reason: str
    cancel_reason: str | None = None
    cancel_orders: tuple[str, ...] = ()
    filled: Decimal = Decimal("0")

    @property
    def unresolved(self) -> bool:
        return self.status == "UNKNOWN"


@dataclass(frozen=True)
class IntentRecoveryReport:
    """一次恢复扫描的汇总（写审计/决定是否解除恢复保护期）。"""

    cancelled_pending: int = 0
    executed: int = 0
    cancelled: int = 0
    rejected: int = 0
    unknown: int = 0
    cancel_requests: tuple[str, ...] = ()
    unresolved_intents: tuple[str, ...] = ()
    details: tuple[dict[str, object], ...] = field(default_factory=tuple)

    @property
    def can_trade(self) -> bool:
        """没有未收敛的 EXECUTING/UNKNOWN intent 才允许恢复正常开仓。"""
        return not self.unresolved_intents


def split_order_ids(raw: object) -> tuple[str, ...]:
    """``intent.order_ids``（逗号分隔 TEXT）→ 去重订单号。"""
    if not isinstance(raw, str):
        return ()
    seen: list[str] = []
    for item in raw.split(","):
        value = item.strip()
        if value and value not in seen:
            seen.append(value)
    return tuple(seen)


def decide_intent_recovery(
    *,
    intent_id: str,
    order_ids: Sequence[str],
    orders: Mapping[str, OrderRecoveryState],
) -> IntentRecoveryDecision:
    """按订单投影决定 intent 终态；无法确认时保持 UNKNOWN 并请求撤单。"""
    if not order_ids:
        return IntentRecoveryDecision(
            intent_id=intent_id,
            status="UNKNOWN",
            reason="重启恢复：intent 缺少 order_id，无法确认柜台状态，保持 UNKNOWN",
        )
    missing = [order_id for order_id in order_ids if order_id not in orders]
    if missing:
        return IntentRecoveryDecision(
            intent_id=intent_id,
            status="UNKNOWN",
            reason=f"重启恢复：本地缺少订单投影 {','.join(missing)}，撤单并等待对账",
            cancel_orders=tuple(missing),
        )
    states = [orders[order_id] for order_id in order_ids]
    active = [state.order_id for state in states if not state.terminal]
    if active:
        return IntentRecoveryDecision(
            intent_id=intent_id,
            status="UNKNOWN",
            reason=f"重启恢复：仍有活动订单 {','.join(active)}，撤单后等待回报",
            cancel_orders=tuple(active),
        )
    filled = sum((state.filled for state in states), Decimal("0"))
    target = sum((state.quantity for state in states), Decimal("0"))
    if target > 0 and filled >= target:
        return IntentRecoveryDecision(
            intent_id=intent_id,
            status="EXECUTED",
            reason=f"重启恢复：累计成交 {filled} >= 委托 {target}",
            filled=filled,
        )
    if target <= 0 and all(str(state.status).upper() == "FILLED" for state in states):
        return IntentRecoveryDecision(
            intent_id=intent_id,
            status="EXECUTED",
            reason=f"重启恢复：全部订单 FILLED，累计成交 {filled}",
            filled=filled,
        )
    if all(str(state.status).upper() == "REJECTED" for state in states):
        return IntentRecoveryDecision(
            intent_id=intent_id,
            status="REJECTED",
            reason="重启恢复：全部订单被柜台拒绝",
            filled=filled,
        )
    return IntentRecoveryDecision(
        intent_id=intent_id,
        status="CANCELLED",
        reason=f"重启恢复：订单终态，累计成交 {filled}/{target}，不再追单",
        cancel_reason=RESTART_RECOVERY_REASON,
        filled=filled,
    )


def ownership_diffs(
    ownership: Sequence[tuple[str, str, str, Decimal]],
    positions: Sequence[DerivedPosition],
    snapshot_state: str,
) -> list[str]:
    """ownership 与柜台持仓逐合约/方向比较；返回差异描述（空 = 一致）。

    柜台今昨仓可能分两行，按 ``(contract, direction)`` 求和；数量必须与
    ownership.remaining_qty 完全一致（多/少都算不一致，避免把外部成交或
    未回填的减仓当成一致）。
    """
    if snapshot_state != SNAPSHOT_OK:
        return [f"BROKER_POSITION_SNAPSHOT_{snapshot_state.upper()}"]
    broker: dict[tuple[str, str], Decimal] = {}
    for item in positions:
        key = (str(item.contract), str(item.direction).upper())
        broker[key] = broker.get(key, Decimal("0")) + Decimal(item.quantity)
    diffs: list[str] = []
    ownership_keys: set[tuple[str, str]] = set()
    for symbol, contract, direction, remaining in ownership:
        key = (str(contract), str(direction).upper())
        ownership_keys.add(key)
        broker_qty = broker.get(key, Decimal("0"))
        if broker_qty != Decimal(remaining):
            diffs.append(f"{symbol}/{contract}/{direction}: ownership={remaining} broker={broker_qty}")
    # P0：柜台有、本实例无归属 = 外部持仓（含其它策略/终端仓位）。
    # 无 ownership 的实例也必须在这里判差异，绝不能因“本实例没有归属”
    # 就当成一致放行（那样外部持仓会直接叠加到新开仓上）。
    for (contract, direction), broker_qty in broker.items():
        if (contract, direction) in ownership_keys or broker_qty == 0:
            continue
        diffs.append(f"EXTERNAL/{contract}/{direction}: ownership=0 broker={broker_qty}")
    return diffs


async def recover_instance_intents(
    session: AsyncSession,
    *,
    instance_id: str,
    account_id: int | None,
    universe_removed: frozenset[str] = frozenset(),
    universe_block_all: bool = False,
) -> IntentRecoveryReport:
    """收敛实例的活动 intent；调用方负责提交事务。

    恢复撤单永远写 CANCEL outbox（与 intent 收敛同事务）；写失败会让整个
    恢复事务回滚，intent 保持 UNKNOWN（阻止重复下单），由 30s 复核重试。

    ``universe_removed`` / ``universe_block_all``（滚动名单 live 重启）：已移出
    品种（或全局阻断）的 OPEN intent 在恢复收敛时使用唯一可审计的取消原因
    ``UNIVERSE_REMOVED`` / ``UNIVERSE_ENTRY_BLOCKED``（PENDING 与活动订单撤单
    outbox 一致）；CLOSE/保护 intent 仍用既有恢复原因。
    """
    rows = list(
        (
            await session.execute(
                select(StrategyOrderIntent).where(
                    StrategyOrderIntent.instance_id == instance_id,
                    StrategyOrderIntent.status.in_(INTENT_ACTIVE_STATUSES),
                    # P0：恢复只能处理当前绑定账号的账本；其它账号（含历史
                    # NULL 归属）不在此收敛/撤单，避免把 A 账号的 intent
                    # 发到 B 账号的柜台。NULL 行下面单独 fail-closed。
                    or_(
                        StrategyOrderIntent.account_id == account_id,
                        StrategyOrderIntent.account_id.is_(None),
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    # C5：timestamptz 列统一写 aware UTC；naive datetime.now() 会被 asyncpg
    # 当成 UTC，造成 8 小时偏移。
    now = datetime.now(UTC)
    removed_symbols = {str(item) for item in universe_removed}

    def _universe_cancel_reason(row: StrategyOrderIntent) -> str | None:
        if str(row.action or "").upper() != "OPEN":
            return None
        if universe_block_all:
            return "UNIVERSE_ENTRY_BLOCKED"
        if str(row.symbol or "") in removed_symbols:
            return "UNIVERSE_REMOVED"
        return None

    cancelled_pending = executed = cancelled = rejected = unknown = 0
    pending_outbox_ids: list[str] = []
    cancel_requests: list[str] = []
    unresolved: list[str] = []
    details: list[dict[str, object]] = []

    for row in rows:
        if row.account_id is None or account_id is None:
            # P0：历史 intent 没有 account_id，无法确认归属哪套柜台账本。
            # fail-closed：保持原状态（不收敛、不撤单、不发单），并计入
            # unresolved 阻止恢复后开仓；由人工/迁移补齐归属后再收敛。
            unknown += 1
            unresolved.append(row.intent_id)
            null_detail: dict[str, object] = {
                "intent_id": row.intent_id,
                "intent_key": row.intent_key,
                "action": row.action,
                "status": row.status,
                "reason": "intent 缺少 account_id，无法确认账号归属，保持原状态",
            }
            details.append(null_detail)
            _audit(session, instance_id=instance_id, detail=null_detail)
            session.add(
                RiskEvent(
                    rule=RISK_RECOVERY_UNKNOWN,
                    severity=RiskSeverity.HIGH,
                    instance_id=instance_id,
                    detail={
                        "instance_id": instance_id,
                        "account_id": account_id,
                        "reason": "INTENT_ACCOUNT_MISSING",
                        **null_detail,
                    },
                )
            )
            continue
        if row.status == "PENDING":
            # 未下发柜台的意图绝不复活；与实例停止同语义（RESTART_DROPPED）；
            # 滚动名单移除/全局阻断的 OPEN 用 UNIVERSE_* 唯一原因（可审计）。
            universe_reason = _universe_cancel_reason(row)
            row.status = "CANCELLED"
            row.cancel_reason = universe_reason or RESTART_DROP_REASON
            row.reason = (
                "滚动名单：品种已移出或全局阻断，未执行的 PENDING OPEN 取消"
                if universe_reason
                else "实例重启：未执行的 PENDING intent 不复活"
            )
            row.updated_at = now
            cancelled_pending += 1
            pending_outbox_ids.append(row.intent_id)
            _audit(
                session,
                instance_id=instance_id,
                detail={
                    "intent_id": row.intent_id,
                    "intent_key": row.intent_key,
                    "status": "CANCELLED",
                    "cancel_reason": row.cancel_reason,
                    "universe_cancel_reason": universe_reason,
                },
            )
            continue

        order_ids = split_order_ids(row.order_ids)
        order_states: dict[str, OrderRecoveryState] = {}
        if order_ids:
            order_rows = list(
                (
                    await session.execute(
                        select(Order).where(
                            Order.order_id.in_(order_ids),
                            # P0：订单投影同样按当前账号过滤；其它账号的同
                            # order_id 行（异常/历史污染）不得参与收敛。
                            Order.account_id == account_id,
                        )
                    )
                )
                .scalars()
                .all()
            )
            order_states = {
                item.order_id: OrderRecoveryState(
                    order_id=item.order_id,
                    status=str(item.status),
                    quantity=Decimal(item.quantity or 0),
                    filled=Decimal(item.filled_quantity or 0),
                )
                for item in order_rows
            }
        decision = decide_intent_recovery(
            intent_id=row.intent_id,
            order_ids=order_ids,
            orders=order_states,
        )
        universe_reason = _universe_cancel_reason(row)
        row.status = decision.status
        if universe_reason and decision.status == "CANCELLED":
            row.cancel_reason = universe_reason
        else:
            row.cancel_reason = decision.cancel_reason
        row.reason = decision.reason
        row.updated_at = now
        # C5 P0：成交后重启时 runtime 内存归属已丢失，必须按订单累计成交
        # 重建/校正 DB ownership；否则柜台有仓而 ownership 缺失/偏大。
        await _recover_ownership_delta(session, row=row, decision=decision, now=now)
        if decision.status == "EXECUTED":
            executed += 1
        elif decision.status == "REJECTED":
            rejected += 1
        elif decision.status == "CANCELLED":
            cancelled += 1
        else:
            unknown += 1
            unresolved.append(row.intent_id)
        for order_id in decision.cancel_orders:
            cancel_requests.append(order_id)
            if account_id is None:
                # 没有明确账号就不发撤单：trade_gateway 无法路由，且可能
                # 误操作其它账号的活动单。
                continue
            # 同事务写 CANCEL outbox；DB 异常必须上抛让整个恢复事务
            # 回滚，绝不出现“撤单已发但状态没落库”。
            try:
                await enqueue_cancel(
                    session,
                    outbox_id=str(uuid.uuid4()),
                    target_order_id=order_id,
                    account_id=account_id,
                    actor="system",
                    reason=universe_reason or RESTART_RECOVERY_REASON,
                )
            except CancelTargetUnavailableError as exc:
                # 恢复读到的活动订单在此刻已终态/无可撤量：订单账本权威，
                # 不建撤单行；intent 保持 UNKNOWN 由 30s 复核再收敛。
                logger.warning(
                    "重启恢复撤单跳过（目标不可撤）order_id=%s instance=%s: %s",
                    order_id,
                    instance_id,
                    exc,
                )
        detail: dict[str, object] = {
            "intent_id": row.intent_id,
            "intent_key": row.intent_key,
            "action": row.action,
            "status": decision.status,
            "reason": decision.reason,
            "cancel_reason": row.cancel_reason,
            "universe_cancel_reason": universe_reason,
            "cancel_orders": list(decision.cancel_orders),
        }
        details.append(detail)
        _audit(session, instance_id=instance_id, detail=detail)
        if decision.unresolved:
            # 只有“无法确认”的 intent 才是风险（可能柜台仍有单），
            # 已收敛的 EXECUTED/CANCELLED/REJECTED 只留审计。
            session.add(
                RiskEvent(
                    rule=RISK_RECOVERY_UNKNOWN,
                    severity=RiskSeverity.MEDIUM,
                    instance_id=instance_id,
                    detail={"instance_id": instance_id, **detail},
                )
            )

    # INV-O2-6：PENDING intent 不复活，其未投递（PENDING/CLAIMED）策略 outbox
    # 必须同事务取消；EXECUTING/UNKNOWN 的 outbox 保持非终态，由 gateway
    # intent 门控与订单收敛决定（§22.6）。
    if pending_outbox_ids:
        await cancel_active_strategy_outbox(
            session,
            instance_id=instance_id,
            signal_ids=pending_outbox_ids,
            result_code=CANCELLED_RESTART_DROPPED,
            trigger="RESTART_RECOVERY",
        )

    return IntentRecoveryReport(
        cancelled_pending=cancelled_pending,
        executed=executed,
        cancelled=cancelled,
        rejected=rejected,
        unknown=unknown,
        cancel_requests=tuple(cancel_requests),
        unresolved_intents=tuple(unresolved),
        details=tuple(details),
    )


async def _recover_ownership_delta(
    session: AsyncSession,
    *,
    row: StrategyOrderIntent,
    decision: IntentRecoveryDecision,
    now: datetime,
) -> None:
    """按收敛结论校正本实例 ownership（OPEN 建仓 / CLOSE 减仓）。

    - UNKNOWN：状态未确认，保留占位与现状，等下一轮收敛；
    - OPEN EXECUTED（或部分成交后 CANCELLED）：opened/remaining=累计成交、
      reserved=0；无占位行时补插（成交后归属缺失是 P0）；
    - OPEN 无成交终态：释放本实例占位，允许下一根重新评估；
    - CLOSE 有成交：remaining -= 成交，减到 0 释放（FLAT）；
    - 补插撞其它实例活动归属：不篡改归属，写 audit + P1 risk（“成交后
      明确冲突回滚/记录”，绝不静默丢失）。
    """
    if row.account_id is None:
        return
    action = str(row.action or "").upper()
    if action not in {"OPEN", "CLOSE"}:
        return
    existing = (
        (
            await session.execute(
                select(StrategyPositionOwnership).where(
                    StrategyPositionOwnership.instance_id == row.instance_id,
                    StrategyPositionOwnership.account_id == row.account_id,
                    StrategyPositionOwnership.symbol == row.symbol,
                    StrategyPositionOwnership.released_at.is_(None),
                )
            )
        )
        .scalars()
        .first()
    )
    filled = Decimal(decision.filled or 0)

    if action == "OPEN":
        if decision.status == "UNKNOWN":
            return
        if filled <= 0:
            if existing is not None and Decimal(existing.reserved_qty or 0) > 0:
                existing.remaining_qty = Decimal("0")
                existing.reserved_qty = Decimal("0")
                existing.released_at = now
                existing.release_reason = RESERVATION_RELEASE_REASON
                existing.updated_at = now
            return
        if existing is None:
            try:
                async with session.begin_nested():
                    session.add(
                        StrategyPositionOwnership(
                            instance_id=row.instance_id,
                            account_id=row.account_id,
                            symbol=row.symbol,
                            contract=row.contract,
                            direction=row.direction,
                            rule_id=row.rule_id,
                            opened_qty=filled,
                            remaining_qty=filled,
                            reserved_qty=Decimal("0"),
                            acquired_at=now,
                        )
                    )
            except IntegrityError as exc:
                if not _is_active_ownership_conflict(exc):
                    raise
                _record_recovery_ownership_conflict(session, row=row, filled=filled)
            return
        existing.opened_qty = filled
        existing.remaining_qty = filled
        existing.reserved_qty = Decimal("0")
        existing.contract = row.contract
        existing.direction = row.direction
        existing.rule_id = row.rule_id
        existing.updated_at = now
        return

    # CLOSE：只有确认成交才回减，避免把未成交平仓当成已减仓。
    if decision.status == "UNKNOWN" or filled <= 0 or existing is None:
        return
    remaining = Decimal(existing.remaining_qty or 0) - filled
    if remaining < 0:
        remaining = Decimal("0")
    existing.remaining_qty = remaining
    existing.reserved_qty = Decimal("0")
    existing.updated_at = now
    if remaining <= 0:
        existing.released_at = now
        existing.release_reason = "FLAT"


def _is_active_ownership_conflict(error: IntegrityError) -> bool:
    """``IntegrityError`` 是否来自 ownership 活动唯一索引。"""
    orig = getattr(error, "orig", None)
    diag = getattr(orig, "diag", None)
    constraint = getattr(diag, "constraint_name", None)
    if constraint:
        return str(constraint) == ACTIVE_OWNERSHIP_INDEX
    return ACTIVE_OWNERSHIP_INDEX in str(orig or error)


def _record_recovery_ownership_conflict(
    session: AsyncSession,
    *,
    row: StrategyOrderIntent,
    filled: Decimal,
) -> None:
    """成交后补插归属撞其它实例：不篡改归属，留 P1 证据。"""
    detail = {
        "intent_id": row.intent_id,
        "intent_key": row.intent_key,
        "instance_id": row.instance_id,
        "account_id": row.account_id,
        "symbol": row.symbol,
        "contract": row.contract,
        "direction": row.direction,
        "filled": str(filled),
        "reason": "RECOVERY_OWNERSHIP_CONFLICT",
    }
    session.add(AuditLog(action=AUDIT_OWNERSHIP_CONFLICT, actor="system", detail=detail))
    session.add(
        RiskEvent(
            rule=RISK_OWNERSHIP_CONFLICT,
            severity=RiskSeverity.HIGH,
            instance_id=row.instance_id,
            detail=detail,
        )
    )


def _audit(
    session: AsyncSession,
    *,
    instance_id: str,
    detail: dict[str, object],
) -> None:
    """恢复审计（append-only；风险事件只对 UNKNOWN 写）。"""
    session.add(
        AuditLog(
            action=AUDIT_INTENT_RECOVERY,
            actor="system",
            detail={"instance_id": instance_id, **detail},
        )
    )


async def evaluate_ownership_consistency(
    session: AsyncSession,
    *,
    instance_id: str,
    account_id: int | None,
    snapshot: BrokerPositionSnapshot | None = None,
) -> list[str]:
    """读 DB ownership 与柜台快照，返回不一致项（空 = 一致）。

    P0：**即使本实例没有 ownership 也必须读柜台快照**——否则外部/其它策略
    持仓会被当成“一致”而放行新开仓；快照不可用、柜台有本实例无归属的
    合约（外部持仓）、数量多出/少掉都返回差异，调用方保持只减仓。
    查询按绑定账号过滤；无账号直接 fail-closed，不跨账号对账。
    """
    if account_id is None:
        return ["OWNERSHIP_ACCOUNT_MISSING"]
    rows = list(
        (
            await session.execute(
                select(StrategyPositionOwnership).where(
                    StrategyPositionOwnership.instance_id == instance_id,
                    StrategyPositionOwnership.released_at.is_(None),
                    StrategyPositionOwnership.account_id == account_id,
                )
            )
        )
        .scalars()
        .all()
    )
    resolved = snapshot or await read_broker_positions(account_id)
    return ownership_diffs(
        [
            (
                row.symbol,
                row.contract,
                row.direction,
                Decimal(row.remaining_qty),
            )
            for row in rows
        ],
        resolved.positions,
        resolved.state,
    )


def recovery_audit_payload(
    instance_id: str,
    report: IntentRecoveryReport,
    *,
    ownership_diffs: Sequence[str] = (),
) -> dict[str, object]:
    """恢复结论审计 payload（不含成交明细，避免写放大）。"""
    return {
        "instance_id": instance_id,
        "cancelled_pending": report.cancelled_pending,
        "executed": report.executed,
        "cancelled": report.cancelled,
        "rejected": report.rejected,
        "unknown": report.unknown,
        "cancel_requests": list(report.cancel_requests),
        "unresolved_intents": list(report.unresolved_intents),
        "ownership_diffs": list(ownership_diffs),
        "can_trade": report.can_trade and not ownership_diffs,
    }


__all__ = [
    "AUDIT_INTENT_RECOVERY",
    "AUDIT_RECOVERY_CONSISTENCY",
    "IntentRecoveryDecision",
    "IntentRecoveryReport",
    "OrderRecoveryState",
    "RESTART_DROP_REASON",
    "RESTART_RECOVERY_REASON",
    "RISK_RECOVERY_INCONSISTENT",
    "RISK_RECOVERY_UNKNOWN",
    "decide_intent_recovery",
    "evaluate_ownership_consistency",
    "ownership_diffs",
    "recover_instance_intents",
    "recovery_audit_payload",
    "split_order_ids",
]
