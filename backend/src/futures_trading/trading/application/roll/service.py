"""换月计划创建/复用/预检与人工/运维 API 入口：
只生成/查询计划与人工状态转换，不发送任何订单。

边界（设计 §6/§7/§10/§12）：
- 消费 ``detector.detect()`` 的候选，调用 ``RollPolicy.decide()`` 生成数量/
  方向/桶/保护单迁移计划；
- 落 ``roll_plans`` + ``roll_legs``，初始状态只可能是 ``WAITING_EXEC_BAR`` 或
  ``MANUAL_REQUIRED``；**不创建 ``executor``、不发单、不改保护单/ownership**；
- 幂等：同一 ``(account_id, symbol, old_contract, new_contract)`` 任何状态已存在
  即复用（INV-ROLL-2）；并发插入由部分唯一索引兜底，``IntegrityError`` 回滚后
  重新查询复用；
- 账号隔离：计划/腿/审计/风险事件 detail 全部带 ``account_id``；审计与风险事件
  按 ``dedup_key`` 去重，写入前取事务级 advisory lock，并发/重入最多一次副作用。
- 异常隔离：单候选创建失败只写 P1 ``ROLL_PLAN_CREATE_FAILED`` 并继续其它候选，
  不中止整轮检测。
- 检测水位/幂等（设计页 D2）：``run_detection`` 以 ``audit_log`` 的
  ``roll.checked``（normal 用 ``roll:checked:{day}``，replay 用
  ``roll:checked:{day}:replay``，preopen 用 ``roll:checked:{day}:preopen``）
  作为入口水位；同一模式重复调用直接返回，
  观察/风险/计划各自保留原有 dedup。``mode="replay"`` 只写观察/审计、不创建
  计划（历史缺水位补判入口；当前不自动扫描历史日、不写生产 DB）。

预检（设计 §7 步骤 1）：
- 不可恢复（归属/本地投影勾稽不成立）→ ``MANUAL_REQUIRED`` + P1；
- 可恢复（16:30 行情不可执行 = 等执行 bar）→ 保持 ``WAITING_EXEC_BAR``，
  原因写 ``last_error`` 与审计，不降级用 TQ/旧价。

``roll_executor``（目标 bar 执行/重试/保护单迁移）是换月执行器；本模块只调用其
人工入口（retry/manual-resolve/cancel，延迟导入避免循环）。人工创建：
``dry_run`` 只返回预检视图（无副作用），真实创建复用同一候选评估后落
``WAITING_EXEC_BAR``；权限/账号隔离在 ``_require_account``/``require_plan_access``
单一出口，路由层只映射 HTTP 状态码。
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from futures_trading.common.instrument import Exchange
from futures_trading.common.order_contract import Direction
from futures_trading.common.risk_severity import RiskSeverity

from ....common.beijing_time import now_cst
from ....common.errors import ValidationError
from ....common.instrument_registry import get_instrument
from ....common.types import ZERO, Quantity
from ...domain.roll_policy import (
    ROLL_LEG_GROUP_MANUAL,
    ROLL_LEG_GROUP_STRATEGY,
    ROLL_LEG_TYPE_CLOSE_OLD,
    ROLL_LEG_TYPE_OPEN_NEW,
    ROLL_LEG_TYPE_PROTECTIVE_CANCEL,
    ROLL_LEG_TYPE_PROTECTIVE_REBUILD,
    ROLL_STATUS_MANUAL_REQUIRED,
    ROLL_TRIGGER_LIVE_PREOPEN,
    ROLL_TRIGGER_MANUAL,
    ROLL_TRIGGER_VALIDATED_EVENT,
    CloseLegPlan,
    RollDecision,
    RollInput,
    RollPolicy,
)
from ...infrastructure.persistence.database import database
from ...infrastructure.persistence.models import (
    ROLL_PLAN_TERMINAL_STATUSES,
    AuditLog,
    RiskEvent,
    RollLeg,
    RollPlan,
    TradeAccount,
)
from .detector import (
    OBS_ACCOUNTS_UNAVAILABLE,
    OBS_CANDIDATE_FAILED,
    OBS_EVENT_CONFLICT,
    OBS_EVENT_UNVERIFIED,
    OBS_INVALID_CONTRACT,
    OBS_MAIN_CONTRACT_MISMATCH,
    OBS_MAIN_CONTRACT_UNAVAILABLE,
    OBS_MULTI_DIRECTION,
    OBS_RETAINED,
    OBS_SNAPSHOT_UNAVAILABLE,
    DetectionReport,
    RollCandidate,
    RollObservation,
    ValidatedRollEvent,
    detect,
    evaluate_manual_candidate,
)
from .events import _audit_once, _risk_once

logger = logging.getLogger(__name__)

# 审计动作（设计 §12；roll.* 前缀，detail 带 account_id/plan_id/dedup_key）。
AUDIT_DETECTED = "roll.detected"
AUDIT_PRECHECK_BLOCKED = "roll.precheck_blocked"
AUDIT_OBSERVED = "roll.observed"
AUDIT_DEFERRED = "roll.deferred"
AUDIT_MANUAL_REQUIRED = "roll.manual_required"
AUDIT_CHECKED = "roll.checked"
# 异常标记：正常盘前计划为空；盘前漏检后 16:30 补检 / 首段后 grace 补检需显式标记。
ABNORMAL_PREOPEN_MISSED_FALLBACK = "PREOPEN_MISSED_FALLBACK"
ABNORMAL_PREOPEN_LATE = "PREOPEN_LATE_AFTER_FIRST_BAR"

# 检测模式：normal 建计划；replay 只写观察/审计、不创建计划。
MODE_NORMAL = "normal"
MODE_REPLAY = "replay"
MODE_PREOPEN = "preopen"
DETECTION_MODES = (MODE_NORMAL, MODE_REPLAY, MODE_PREOPEN)
OBS_REPLAY_ONLY = "REPLAY_ONLY"

# 风险事件（设计 §12；ROLL_DETECTION_FAILED 用于维护流程异常）。
RISK_MANUAL_REQUIRED = "ROLL_MANUAL_REQUIRED"
RISK_COST_UNKNOWN = "ROLL_COST_UNKNOWN"
RISK_REDUCED = "ROLL_REDUCED_BY_POSITION_LIMIT"
RISK_RETAINED = "ROLL_RETAINED_SKIPPED"
RISK_VALIDATED_UNAVAILABLE = "ROLL_VALIDATED_UNAVAILABLE"
RISK_PRECHECK_UNAVAILABLE = "ROLL_PRECHECK_UNAVAILABLE"
RISK_DETECTION_FAILED = "ROLL_DETECTION_FAILED"
# 单候选创建/评估失败（不中止整轮检测）；设计 §12 表外新增，detail 带错误原因。
RISK_PLAN_FAILED = "ROLL_PLAN_CREATE_FAILED"

# API 错误码（设计 §14.3）；``ROLL_PLAN_EXISTS`` 不报错，复用返回 200。
ERROR_PLAN_EXISTS = "ROLL_PLAN_EXISTS"
ERROR_PRECHECK_BLOCKED = "ROLL_PRECHECK_BLOCKED"
ERROR_PLAN_NOT_FOUND = "ROLL_NOT_FOUND"
ERROR_STATE_INVALID = "ROLL_STATE_INVALID"
ERROR_FORBIDDEN = "ROLL_FORBIDDEN"


# 观察原因 → 风险事件（无映射的只写审计，避免噪音）。
_OBSERVATION_RISKS: dict[str, tuple[str, RiskSeverity]] = {
    OBS_RETAINED: (RISK_RETAINED, RiskSeverity.HIGH),
    OBS_SNAPSHOT_UNAVAILABLE: (RISK_PRECHECK_UNAVAILABLE, RiskSeverity.HIGH),
    OBS_EVENT_CONFLICT: (RISK_MANUAL_REQUIRED, RiskSeverity.HIGH),
    OBS_EVENT_UNVERIFIED: (RISK_VALIDATED_UNAVAILABLE, RiskSeverity.HIGH),
    OBS_INVALID_CONTRACT: (RISK_MANUAL_REQUIRED, RiskSeverity.HIGH),
    OBS_MULTI_DIRECTION: (RISK_MANUAL_REQUIRED, RiskSeverity.HIGH),
    OBS_ACCOUNTS_UNAVAILABLE: (RISK_VALIDATED_UNAVAILABLE, RiskSeverity.HIGH),
    # 主力解析不可用/与 validated 事件不一致 → 不判定，按 validated 校验失败处理。
    OBS_MAIN_CONTRACT_UNAVAILABLE: (RISK_VALIDATED_UNAVAILABLE, RiskSeverity.HIGH),
    OBS_MAIN_CONTRACT_MISMATCH: (RISK_VALIDATED_UNAVAILABLE, RiskSeverity.HIGH),
    OBS_CANDIDATE_FAILED: (RISK_PLAN_FAILED, RiskSeverity.HIGH),
}
# 可恢复前置观察：不写完成水位，允许同日修复后重判；replay 不写 RiskEvent。
_RECOVERABLE_OBSERVATIONS = frozenset(
    {OBS_ACCOUNTS_UNAVAILABLE, OBS_SNAPSHOT_UNAVAILABLE, OBS_MAIN_CONTRACT_UNAVAILABLE, OBS_CANDIDATE_FAILED}
)


@dataclass(frozen=True)
class PlanOutcome:
    """单候选的落库结果（供维护日志与测试断言）。"""

    plan_id: str | None
    status: str
    reused: bool
    manual_required: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class CandidateEvaluation:
    """候选的纯计算结果（不落库）：dry_run 预检与真实创建共用。"""

    candidate: RollCandidate
    decision: RollDecision
    reasons: tuple[str, ...]
    manual_required: bool
    status: str
    legs: tuple[RollLeg, ...]


class RollError(Exception):
    """换月 API 业务错误（设计 §14.3）；路由层映射为 ``{code, message, context}``。"""

    def __init__(self, status_code: int, code: str, message: str, **context: Any) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.context = context


def _symbol_is_shfe_like(symbol: str) -> bool | None:
    """交易所需平今/平昨拆分：SHFE/INE 为 True；元数据缺失返回 None（fail-closed）。"""
    try:
        instrument = get_instrument(symbol)
    except KeyError:
        return None
    return instrument.exchange in (Exchange.SHFE, Exchange.INE)


def _ownership_kind(decision: RollDecision) -> str:
    manual_rollable = Decimal(decision.manual_qty) - Decimal(decision.cost_unknown_qty)
    if Decimal(decision.strategy_qty) > ZERO and manual_rollable > ZERO:
        return "MIXED"
    if Decimal(decision.strategy_qty) > ZERO:
        return "STRATEGY"
    return "MANUAL"


def _build_input(candidate: RollCandidate) -> RollInput:
    """组装 RollInput：数量来自检测勾稽，成本基准优先柜台均价（设计 §8）。

    旧仓开仓基准价：柜台均价 → 本地成交加权均价 → 缺失（``COST_UNKNOWN``）。
    系统外仓是否可迁移仍只看柜台均价（``broker_avg_price``）。
    """
    if candidate.broker_avg_price is not None:
        cost_basis = candidate.broker_avg_price
        cost_basis_source = "BROKER_AVG"
    elif candidate.trades_avg_price is not None:
        cost_basis = candidate.trades_avg_price
        cost_basis_source = "TRADES"
    else:
        cost_basis = None
        cost_basis_source = None
    return RollInput(
        symbol=candidate.symbol,
        old_contract=candidate.old_contract,
        new_contract=candidate.new_contract,
        direction=candidate.direction,
        net_qty=candidate.net_qty,
        strategy_qty=candidate.strategy_qty,
        manual_qty=candidate.manual_qty,
        today_qty=candidate.today_qty,
        yesterday_qty=candidate.yesterday_qty,
        external_qty=candidate.external_qty,
        position_cap_remaining=candidate.position_cap_remaining,
        protectives=candidate.protectives,
        cost_basis_price=cost_basis,
        cost_basis_source=cost_basis_source,
        broker_avg_price=candidate.broker_avg_price,
        quote_ready=candidate.quote_ready,
        shfe_like=_symbol_is_shfe_like(candidate.symbol),
    )


def _allocate_close_legs(
    decision: RollDecision, strategy_qty: Decimal, manual_qty: Decimal
) -> list[tuple[str, CloseLegPlan]]:
    """把 policy 的平旧桶按归属组拆分（策略优先占今仓），组内顺序稳定。

    ``RollPolicy`` 输出的是账户级桶；``roll_legs`` 需要 ``leg_group`` 唯一键。
    策略/手工总量之和必须等于计划量（policy 已保证）。
    """
    groups: list[tuple[str, Decimal]] = [
        (ROLL_LEG_GROUP_STRATEGY, strategy_qty),
        (ROLL_LEG_GROUP_MANUAL, manual_qty),
    ]
    out: list[tuple[str, CloseLegPlan]] = []
    group_index = 0
    for leg in decision.close_legs:
        remaining = Decimal(leg.quantity)
        while remaining > ZERO and group_index < len(groups):
            group, available = groups[group_index]
            take = min(remaining, available)
            if take > ZERO:
                out.append((group, CloseLegPlan(leg.offset, Quantity(take))))
                remaining -= take
                groups[group_index] = (group, available - take)
            if groups[group_index][1] <= ZERO:
                group_index += 1
    return out


def _build_legs(decision: RollDecision, candidate: RollCandidate) -> list[RollLeg]:
    """生成计划腿（仅 WAITING_EXEC_BAR/PRECHECK_OK 时需要执行的动作）。"""
    legs: list[RollLeg] = []
    seq_by_key: dict[tuple[str, str, str], int] = {}

    def add(
        *,
        leg_group: str,
        leg_type: str,
        contract: str,
        direction: Direction,
        quantity: Decimal,
        filled: Decimal = ZERO,
        cost_basis_source: str | None = None,
        cost_basis_price: Decimal | None = None,
        protective_id: str | None = None,
        status: str = "PENDING",
    ) -> None:
        if quantity <= ZERO:
            return
        key = (leg_group, leg_type, contract)
        seq = seq_by_key.get(key, 0)
        seq_by_key[key] = seq + 1
        legs.append(
            RollLeg(
                leg_group=leg_group,
                leg_type=leg_type,
                seq=seq,
                contract=contract,
                direction=direction.value,
                quantity=Decimal(quantity),
                filled_qty=Decimal(filled),
                cost_basis_source=cost_basis_source,
                cost_basis_price=cost_basis_price,
                protective_id=protective_id,
                status=status,
                attempts=0,
            )
        )

    strategy_close = Decimal(decision.strategy_qty)
    manual_close = Decimal(decision.manual_qty) - Decimal(decision.cost_unknown_qty)
    close_allocated = ZERO
    for group, close_leg in _allocate_close_legs(decision, strategy_close, manual_close):
        close_allocated += Decimal(close_leg.quantity)
        add(
            leg_group=group,
            leg_type=ROLL_LEG_TYPE_CLOSE_OLD,
            contract=candidate.old_contract,
            direction=candidate.direction,
            quantity=Decimal(close_leg.quantity),
            status="PENDING",
        )
    if close_allocated != Decimal(decision.close_qty):
        # 组分配与 policy 桶不一致属于实现缺陷：宁可失败也不落半成品计划。
        raise ValueError(f"换月平旧组分配不一致：{close_allocated} != {decision.close_qty}")
    for open_plan in decision.open_legs:
        add(
            leg_group=open_plan.leg_group,
            leg_type=ROLL_LEG_TYPE_OPEN_NEW,
            contract=candidate.new_contract,
            direction=candidate.direction,
            quantity=Decimal(open_plan.quantity),
        )
    specs = {spec.protective_id: spec for spec in candidate.protectives}
    for protective_id in decision.protective_cancel_ids:
        spec = specs.get(protective_id)
        if spec is None:
            continue
        add(
            leg_group=spec.leg_group,
            leg_type=ROLL_LEG_TYPE_PROTECTIVE_CANCEL,
            contract=candidate.old_contract,
            direction=candidate.direction,
            quantity=Decimal(spec.quantity),
            protective_id=protective_id,
        )
    for migration in decision.protective_plans:
        add(
            leg_group=migration.leg_group,
            leg_type=ROLL_LEG_TYPE_PROTECTIVE_REBUILD,
            contract=candidate.new_contract,
            direction=candidate.direction,
            quantity=Decimal(migration.quantity),
            cost_basis_source=migration.cost_basis_source,
            cost_basis_price=Decimal(migration.cost_basis_price),
            protective_id=migration.protective_id,
        )
    return legs


def _plan_detail(candidate: RollCandidate, **extra: Any) -> dict[str, Any]:
    detail: dict[str, Any] = {
        "account_id": candidate.account_id,
        "symbol": candidate.symbol,
        "old_contract": candidate.old_contract,
        "new_contract": candidate.new_contract,
        "direction": candidate.direction.value,
        "event_ts": candidate.event_ts.isoformat(),
        "position_cap_source": candidate.position_cap_source,
        "precheck_blockers": list(candidate.precheck_blockers),
    }
    detail.update(extra)
    return detail


async def _find_plan(
    session: AsyncSession,
    *,
    account_id: int,
    symbol: str,
    old_contract: str,
    new_contract: str,
) -> RollPlan | None:
    """同 key 的非终态计划；终态计划不复用（设计 §10：先查非终态）。

    终态（``COMPLETED``/``MANUAL_REQUIRED``/``CANCELLED``）复用会让后续请求
    永远拿不到新计划（尤其 COMPLETED 后同 key 重新移仓），因此只复用活动计划；
    部分唯一索引同样只覆盖非终态，终态后允许创建新计划。
    """
    return (
        await session.execute(
            select(RollPlan)
            .where(
                RollPlan.account_id == account_id,
                RollPlan.symbol == symbol,
                RollPlan.old_contract == old_contract,
                RollPlan.new_contract == new_contract,
                RollPlan.status.not_in(ROLL_PLAN_TERMINAL_STATUSES),
            )
            .order_by(RollPlan.id)
            .limit(1)
        )
    ).scalar_one_or_none()


def _new_plan_id() -> str:
    return f"roll-{uuid.uuid4().hex[:12]}"


def _evaluate_candidate(candidate: RollCandidate) -> CandidateEvaluation:
    """候选 → policy 决策（纯计算，不碰 DB）；dry_run 与真实创建共用。"""
    decision = RollPolicy().decide(_build_input(candidate))
    reasons = tuple(dict.fromkeys(list(decision.blocked_reasons) + list(candidate.precheck_blockers)))
    manual = decision.manual_required or bool(candidate.precheck_blockers)
    status = ROLL_STATUS_MANUAL_REQUIRED if manual else decision.initial_status
    # 先构建腿（纯计算，不碰 DB）：组分配不一致会直接失败，避免落半成品计划。
    legs = () if manual else tuple(_build_legs(decision, candidate))
    return CandidateEvaluation(
        candidate=candidate,
        decision=decision,
        reasons=reasons,
        manual_required=manual,
        status=status,
        legs=legs,
    )


def _detection_trigger_source(mode: str) -> str:
    return ROLL_TRIGGER_LIVE_PREOPEN if mode == MODE_PREOPEN else ROLL_TRIGGER_VALIDATED_EVENT


def _detection_abnormal_reason(mode: str, event_ts: datetime, moment: datetime) -> str | None:
    """返回自动检测计划的异常标记；盘前按期前/首段前建计划返回空。"""
    if mode == MODE_NORMAL:
        return ABNORMAL_PREOPEN_MISSED_FALLBACK
    if mode == MODE_PREOPEN and moment >= event_ts:
        return ABNORMAL_PREOPEN_LATE
    return None


async def create_or_reuse_plan(
    candidate: RollCandidate,
    *,
    now: datetime | None = None,
    trigger_source: str = ROLL_TRIGGER_VALIDATED_EVENT,
    abnormal_reason: str | None = None,
    actor: str = "system",
) -> PlanOutcome:
    """创建或复用计划；只落状态与腿，不发单（INV-ROLL-2/12/21）。

    ``trigger_source`` 区分盘前实时检测（live_preopen）、盘后补检（validated_event）
    与手工/运维入口（manual）；``abnormal_reason`` 仅在新计划创建时落库，复用不改写。
    """
    moment = now or now_cst()
    evaluation = _evaluate_candidate(candidate)
    decision = evaluation.decision
    reasons = list(evaluation.reasons)
    manual = evaluation.manual_required
    status = evaluation.status
    planned_legs = list(evaluation.legs)
    plan_id = _new_plan_id()

    async with database.session() as session:
        existing = await _find_plan(
            session,
            account_id=candidate.account_id,
            symbol=candidate.symbol,
            old_contract=candidate.old_contract,
            new_contract=candidate.new_contract,
        )
        if existing is not None:
            return PlanOutcome(
                plan_id=existing.plan_id,
                status=existing.status,
                reused=True,
                manual_required=existing.status == ROLL_STATUS_MANUAL_REQUIRED,
                reasons=evaluation.reasons,
            )

        plan = RollPlan(
            plan_id=plan_id,
            owner_id=candidate.owner_id,
            account_id=candidate.account_id,
            symbol=candidate.symbol,
            old_contract=candidate.old_contract,
            new_contract=candidate.new_contract,
            direction=candidate.direction.value,
            trigger_source=trigger_source,
            abnormal_reason=abnormal_reason,
            status=status,
            ownership_kind=_ownership_kind(decision),
            planned_qty=Decimal(decision.planned_qty),
            strategy_qty=Decimal(decision.strategy_qty),
            manual_qty=Decimal(decision.manual_qty),
            external_qty=Decimal(decision.external_qty),
            cost_unknown_qty=Decimal(decision.cost_unknown_qty),
            reduced_qty=Decimal(decision.reduced_qty),
            close_filled=ZERO,
            open_filled=ZERO,
            cost_basis_source=decision.cost_basis_source,
            cost_basis_price=decision.cost_basis_price,
            event_ts=candidate.event_ts,
            decision_ts=moment,
            target_exec_bar_ts=None,
            detected_at=moment,
            last_error=";".join(dict.fromkeys(reasons)) or None,
        )
        try:
            async with session.begin_nested():
                session.add(plan)
                await session.flush()
                for leg in planned_legs:
                    leg.plan_id = int(plan.id)
                    session.add(leg)
                if planned_legs:
                    await session.flush()
        except IntegrityError as exc:
            if "uq_roll_plans_active" not in str(exc.orig):
                raise
            existing = await _find_plan(
                session,
                account_id=candidate.account_id,
                symbol=candidate.symbol,
                old_contract=candidate.old_contract,
                new_contract=candidate.new_contract,
            )
            if existing is None:
                raise
            return PlanOutcome(
                plan_id=existing.plan_id,
                status=existing.status,
                reused=True,
                manual_required=existing.status == ROLL_STATUS_MANUAL_REQUIRED,
                reasons=evaluation.reasons,
            )

        detail = _plan_detail(
            candidate,
            plan_id=plan_id,
            status=status,
            planned_qty=str(decision.planned_qty),
            strategy_qty=str(decision.strategy_qty),
            manual_qty=str(decision.manual_qty),
            external_qty=str(decision.external_qty),
            cost_unknown_qty=str(decision.cost_unknown_qty),
            reduced_qty=str(decision.reduced_qty),
            blocked_reasons=list(reasons),
            trigger_source=trigger_source,
            abnormal_reason=abnormal_reason,
            deferred=decision.deferred,
            executable=decision.executable,
        )
        await _audit_once(
            session,
            action=AUDIT_DETECTED,
            dedup_key=f"roll:{plan_id}:detected",
            detail=detail,
            actor=actor,
        )
        if manual:
            await _audit_once(
                session,
                action=AUDIT_PRECHECK_BLOCKED,
                dedup_key=f"roll:{plan_id}:precheck_blocked",
                detail=detail,
                actor=actor,
            )
            await _audit_once(
                session,
                action=AUDIT_MANUAL_REQUIRED,
                dedup_key=f"roll:{plan_id}:manual_required",
                detail=detail,
                actor=actor,
            )
            await _risk_once(
                session,
                rule=RISK_MANUAL_REQUIRED,
                severity=RiskSeverity.HIGH,
                dedup_key=f"roll:{plan_id}:manual_required",
                detail=detail,
            )
        if decision.deferred:
            await _audit_once(
                session,
                action=AUDIT_DEFERRED,
                dedup_key=f"roll:{plan_id}:deferred",
                detail=detail,
                actor=actor,
            )
        if Decimal(decision.cost_unknown_qty) > ZERO:
            await _risk_once(
                session,
                rule=RISK_COST_UNKNOWN,
                severity=RiskSeverity.HIGH,
                dedup_key=f"roll:{plan_id}:cost_unknown",
                detail=detail,
            )
        if Decimal(decision.reduced_qty) > ZERO:
            await _risk_once(
                session,
                rule=RISK_REDUCED,
                severity=RiskSeverity.MEDIUM,
                dedup_key=f"roll:{plan_id}:reduced",
                detail=detail,
            )

    return PlanOutcome(
        plan_id=plan_id,
        status=status,
        reused=False,
        manual_required=manual,
        reasons=evaluation.reasons,
    )


# ---------------------------------------------------------------- 人工/运维 API


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment is not None else None


def _leg_view(leg: RollLeg) -> dict[str, Any]:
    """腿视图；无基准价的腿成本字段显式 ``NOT_APPLICABLE``（设计 §14.3）。"""
    return {
        "leg_group": leg.leg_group,
        "leg_type": leg.leg_type,
        "seq": int(leg.seq),
        "contract": leg.contract,
        "direction": leg.direction,
        "quantity": str(leg.quantity),
        "filled_qty": str(leg.filled_qty),
        "status": leg.status,
        "protective_id": leg.protective_id,
        "cost_basis_source": leg.cost_basis_source or "NOT_APPLICABLE",
        "cost_basis_price": (str(leg.cost_basis_price) if leg.cost_basis_price is not None else "NOT_APPLICABLE"),
        "error": leg.error,
    }


def _plan_view(
    plan: RollPlan,
    *,
    legs: list[RollLeg] | None = None,
    events: list[AuditLog] | None = None,
    risks: list[RiskEvent] | None = None,
) -> dict[str, Any]:
    """计划视图：数量/状态/成本/失败原因；详情额外带腿、事件与风险。"""
    view: dict[str, Any] = {
        "plan_id": plan.plan_id,
        "owner_id": int(plan.owner_id),
        "account_id": int(plan.account_id),
        "symbol": plan.symbol,
        "old_contract": plan.old_contract,
        "new_contract": plan.new_contract,
        "direction": plan.direction,
        "trigger_source": plan.trigger_source,
        "abnormal_reason": plan.abnormal_reason,
        "status": plan.status,
        "ownership_kind": plan.ownership_kind,
        "planned_qty": str(plan.planned_qty),
        "strategy_qty": str(plan.strategy_qty),
        "manual_qty": str(plan.manual_qty),
        "external_qty": str(plan.external_qty),
        "cost_unknown_qty": str(plan.cost_unknown_qty),
        "reduced_qty": str(plan.reduced_qty),
        "close_filled": str(plan.close_filled),
        "open_filled": str(plan.open_filled),
        "cost_basis_source": plan.cost_basis_source or "NOT_APPLICABLE",
        "cost_basis_price": (str(plan.cost_basis_price) if plan.cost_basis_price is not None else "NOT_APPLICABLE"),
        "event_ts": _iso(plan.event_ts),
        "decision_ts": _iso(plan.decision_ts),
        "target_exec_bar_ts": _iso(plan.target_exec_bar_ts),
        "detected_at": _iso(plan.detected_at),
        "started_at": _iso(plan.started_at),
        "finished_at": _iso(plan.finished_at),
        "attempts": int(plan.attempts),
        "last_error": plan.last_error,
    }
    if legs is not None:
        view["legs"] = [_leg_view(leg) for leg in legs]
    if events is not None:
        view["events"] = [
            {
                "action": row.action,
                "actor": row.actor,
                "detail": row.detail,
                "created_at": _iso(row.created_at),
            }
            for row in events
        ]
    if risks is not None:
        view["risks"] = [
            {
                "rule": row.rule,
                "severity": row.severity,
                "detail": row.detail,
                "created_at": _iso(row.created_at),
            }
            for row in risks
        ]
    return view


def _evaluation_view(evaluation: CandidateEvaluation) -> dict[str, Any]:
    """dry_run 预检结果（无副作用）：数量/阻断原因/腿计划/成本口径。"""
    candidate = evaluation.candidate
    decision = evaluation.decision
    return {
        "dry_run": True,
        "account_id": candidate.account_id,
        "symbol": candidate.symbol,
        "old_contract": candidate.old_contract,
        "new_contract": candidate.new_contract,
        "direction": candidate.direction.value,
        "status": evaluation.status,
        "manual_required": evaluation.manual_required,
        "reasons": list(evaluation.reasons),
        "planned_qty": str(decision.planned_qty),
        "strategy_qty": str(decision.strategy_qty),
        "manual_qty": str(decision.manual_qty),
        "external_qty": str(decision.external_qty),
        "cost_unknown_qty": str(decision.cost_unknown_qty),
        "reduced_qty": str(decision.reduced_qty),
        "cost_basis_source": decision.cost_basis_source or "NOT_APPLICABLE",
        "cost_basis_price": (
            str(decision.cost_basis_price) if decision.cost_basis_price is not None else "NOT_APPLICABLE"
        ),
        "executable": decision.executable,
        "deferred": decision.deferred,
        "legs": [_leg_view(leg) for leg in evaluation.legs],
    }


async def _require_account(account_id: int, *, owner_id: int, is_admin: bool) -> tuple[int, int]:
    """账号存在性/归属校验；非 owner 403 ``ROLL_FORBIDDEN``（设计 §14.3）。"""
    async with database.session() as session:
        account = await session.get(TradeAccount, int(account_id))
        if account is None:
            raise RollError(404, ERROR_PLAN_NOT_FOUND, f"交易账号 {account_id} 不存在")
        account_owner = int(account.owner_id) if account.owner_id is not None else 0
        if not is_admin and account_owner != int(owner_id):
            raise RollError(403, ERROR_FORBIDDEN, "无权操作他人交易账号")
        return int(account.id), account_owner


async def _manual_evaluation(
    *,
    account_id: int,
    symbol: str,
    old_contract: str,
    new_contract: str,
    now: datetime | None = None,
) -> CandidateEvaluation:
    """手工预检（只读）：detector 勾稽 + policy 决策；阻断即 409。"""
    observation = await evaluate_manual_candidate(
        account_id=account_id,
        symbol=symbol,
        old_contract=old_contract,
        new_contract=new_contract,
        event_ts=now,
    )
    if isinstance(observation, RollObservation):
        raise RollError(
            409,
            ERROR_PRECHECK_BLOCKED,
            f"换月预检未通过：{observation.reason}",
            account_id=observation.account_id,
            symbol=observation.symbol,
            old_contract=observation.old_contract,
            new_contract=observation.new_contract,
            reason=observation.reason,
            detail=observation.detail,
        )
    evaluation = _evaluate_candidate(observation)
    if evaluation.manual_required:
        raise RollError(
            409,
            ERROR_PRECHECK_BLOCKED,
            "换月预检被阻断，需人工处理",
            account_id=observation.account_id,
            symbol=observation.symbol,
            old_contract=observation.old_contract,
            new_contract=observation.new_contract,
            reasons=list(evaluation.reasons),
        )
    return evaluation


async def preview_manual_plan(
    *,
    account_id: int,
    symbol: str,
    old_contract: str,
    new_contract: str,
    owner_id: int,
    is_admin: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """``dry_run=true``：只返回预检结果，不写计划/腿/审计（无副作用）。"""
    await _require_account(account_id, owner_id=owner_id, is_admin=is_admin)
    moment = now or now_cst()
    evaluation = await _manual_evaluation(
        account_id=account_id,
        symbol=symbol,
        old_contract=old_contract,
        new_contract=new_contract,
        now=moment,
    )
    return _evaluation_view(evaluation)


async def create_manual_plan(
    *,
    account_id: int,
    symbol: str,
    old_contract: str,
    new_contract: str,
    owner_id: int,
    is_admin: bool = False,
    actor: str = "system",
    now: datetime | None = None,
) -> dict[str, Any]:
    """``dry_run=false``：创建/复用计划（``WAITING_EXEC_BAR``），不发单。

    重复 POST 同 ``(account_id, symbol, old, new)`` 只复用**非终态**计划，
    返回 ``reused=true`` + 200（设计 §10/§14.3 ``ROLL_PLAN_EXISTS``）；终态后
    重新创建新计划（响应结构与新建一致）。
    """
    await _require_account(account_id, owner_id=owner_id, is_admin=is_admin)
    moment = now or now_cst()
    async with database.session() as session:
        existing = await _find_plan(
            session,
            account_id=account_id,
            symbol=symbol,
            old_contract=old_contract,
            new_contract=new_contract,
        )
        if existing is not None:
            reasons = [item for item in str(existing.last_error or "").split(";") if item]
            return {
                "dry_run": False,
                "plan_id": existing.plan_id,
                "status": existing.status,
                "reused": True,
                "account_id": int(existing.account_id),
                "symbol": existing.symbol,
                "old_contract": existing.old_contract,
                "new_contract": existing.new_contract,
                "manual_required": existing.status == ROLL_STATUS_MANUAL_REQUIRED,
                "reasons": reasons,
            }
    evaluation = await _manual_evaluation(
        account_id=account_id,
        symbol=symbol,
        old_contract=old_contract,
        new_contract=new_contract,
        now=moment,
    )
    outcome = await create_or_reuse_plan(
        evaluation.candidate,
        now=moment,
        trigger_source=ROLL_TRIGGER_MANUAL,
        actor=actor,
    )
    return {
        "dry_run": False,
        "plan_id": outcome.plan_id,
        "status": outcome.status,
        "reused": outcome.reused,
        "account_id": account_id,
        "symbol": symbol,
        "old_contract": old_contract,
        "new_contract": new_contract,
        "manual_required": outcome.manual_required,
        "reasons": list(outcome.reasons),
    }


async def list_roll_plans(
    *,
    account_ids: list[int] | None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """计划列表；``account_ids=None`` 表示 aggregate（仅管理员路由可产生）。"""
    async with database.session() as session:
        stmt = select(RollPlan).order_by(RollPlan.detected_at.desc(), RollPlan.id.desc())
        if account_ids is not None:
            stmt = stmt.where(RollPlan.account_id.in_(account_ids))
        if status:
            stmt = stmt.where(RollPlan.status == status)
        rows = (await session.execute(stmt)).scalars().all()
        return [_plan_view(row) for row in rows]


async def require_plan_access(plan_id: str, *, owner_id: int, is_admin: bool = False) -> None:
    """计划存在性 + 归属校验（写/详情入口统一出口）。"""
    async with database.session() as session:
        plan = (await session.execute(select(RollPlan).where(RollPlan.plan_id == plan_id))).scalar_one_or_none()
        if plan is None:
            raise RollError(404, ERROR_PLAN_NOT_FOUND, f"换月计划 {plan_id} 不存在")
        if not is_admin and int(plan.owner_id) != int(owner_id):
            raise RollError(403, ERROR_FORBIDDEN, "无权操作他人换月计划")


async def get_roll_plan(plan_id: str, *, owner_id: int, is_admin: bool = False) -> dict[str, Any]:
    """计划详情：腿、事件、风险事件、失败原因与成本字段。"""
    await require_plan_access(plan_id, owner_id=owner_id, is_admin=is_admin)
    async with database.session() as session:
        plan = (await session.execute(select(RollPlan).where(RollPlan.plan_id == plan_id))).scalar_one()
        legs = list(
            (
                await session.execute(select(RollLeg).where(RollLeg.plan_id == int(plan.id)).order_by(RollLeg.id))
            ).scalars()
        )
        events = list(
            (
                await session.execute(
                    select(AuditLog)
                    .where(
                        AuditLog.action.like("roll.%"),
                        AuditLog.detail["plan_id"].astext == plan_id,
                    )
                    .order_by(AuditLog.id)
                )
            ).scalars()
        )
        risks = list(
            (
                await session.execute(
                    select(RiskEvent).where(RiskEvent.detail["plan_id"].astext == plan_id).order_by(RiskEvent.id)
                )
            ).scalars()
        )
        return _plan_view(plan, legs=legs, events=events, risks=risks)


async def retry_roll_plan(
    plan_id: str,
    *,
    owner_id: int,
    is_admin: bool = False,
    actor: str,
    reason: str = "manual_retry",
) -> dict[str, Any]:
    """人工重试：仅 ``MANUAL_REQUIRED``/``RETRY_WAIT``（设计 §11）。"""
    await require_plan_access(plan_id, owner_id=owner_id, is_admin=is_admin)
    from .executor_admin import retry_plan

    try:
        return await retry_plan(plan_id, actor=actor, reason=reason)
    except KeyError as exc:
        raise RollError(404, ERROR_PLAN_NOT_FOUND, str(exc)) from exc
    except ValueError as exc:
        raise RollError(409, ERROR_STATE_INVALID, str(exc)) from exc


async def manual_resolve_roll_plan(
    plan_id: str, *, owner_id: int, is_admin: bool, actor: str, reason: str
) -> dict[str, Any]:
    """人工确认已线下处理；原因必填（设计 §11）。"""
    if not str(reason).strip():
        raise ValidationError("reason 不能为空")
    await require_plan_access(plan_id, owner_id=owner_id, is_admin=is_admin)
    from .executor_admin import manual_resolve_plan

    try:
        return await manual_resolve_plan(plan_id, actor=actor, reason=reason)
    except KeyError as exc:
        raise RollError(404, ERROR_PLAN_NOT_FOUND, str(exc)) from exc
    except ValueError as exc:
        raise RollError(409, ERROR_STATE_INVALID, str(exc)) from exc


async def cancel_roll_plan(
    plan_id: str,
    *,
    owner_id: int,
    is_admin: bool = False,
    actor: str,
    reason: str = "manual_cancel",
) -> dict[str, Any]:
    """取消未提交平旧/无成交的计划（设计 §11/INV-ROLL-17）。"""
    await require_plan_access(plan_id, owner_id=owner_id, is_admin=is_admin)
    from .executor_admin import cancel_plan

    try:
        return await cancel_plan(plan_id, actor=actor, reason=reason)
    except KeyError as exc:
        raise RollError(404, ERROR_PLAN_NOT_FOUND, str(exc)) from exc
    except ValueError as exc:
        raise RollError(409, ERROR_STATE_INVALID, str(exc)) from exc


async def record_observation(observation: RollObservation, *, day: date, emit_risk: bool = True) -> None:
    """记录不建计划的观察（无仓/retained/disabled/数据不可用/事件冲突）。

    ``emit_risk=False`` 仅写 ``roll.observed`` 审计（replay 模式用，不产生 HIGH 风险事件）。
    """
    detail: dict[str, Any] = {
        "account_id": observation.account_id,
        "symbol": observation.symbol,
        "old_contract": observation.old_contract,
        "new_contract": observation.new_contract,
        "reason": observation.reason,
        "detail": observation.detail,
        "event_ts": observation.event_ts.isoformat() if observation.event_ts is not None else None,
    }
    dedup_key = (
        f"roll:observed:{day.isoformat()}:{observation.account_id}:{observation.symbol}:"
        f"{observation.old_contract}:{observation.new_contract}:{observation.reason}"
    )
    async with database.session() as session:
        await _audit_once(session, action=AUDIT_OBSERVED, dedup_key=dedup_key, detail=detail)
        risk = _OBSERVATION_RISKS.get(observation.reason)
        if emit_risk and risk is not None:
            rule, severity = risk
            await _risk_once(
                session,
                rule=rule,
                severity=severity,
                dedup_key=dedup_key,
                detail=detail,
            )


async def _record_validated_unavailable(
    *,
    day: date,
    reason: str,
    detail_text: str,
) -> None:
    """validated 文件/维护刷新不可用：P1 + 审计，不生成任何计划。"""
    detail: dict[str, Any] = {
        "account_id": None,
        "symbol": None,
        "reason": reason,
        "detail": detail_text,
    }
    dedup_key = f"roll:validated_unavailable:{day.isoformat()}:{reason}"
    async with database.session() as session:
        await _audit_once(
            session,
            action=AUDIT_PRECHECK_BLOCKED,
            dedup_key=dedup_key,
            detail=detail,
        )
        await _risk_once(
            session,
            rule=RISK_VALIDATED_UNAVAILABLE,
            severity=RiskSeverity.HIGH,
            dedup_key=dedup_key,
            detail=detail,
        )


async def record_plan_failure(candidate: RollCandidate, error: str, *, day: date) -> None:
    """单候选创建失败：写 P1 + 审计（不中止其它候选，设计 INV-ROLL-20）。

    DB 写入失败时只记日志，不得反向拖垮整轮检测（调用方已在异常分支）。
    """
    detail: dict[str, Any] = {
        "account_id": candidate.account_id,
        "symbol": candidate.symbol,
        "old_contract": candidate.old_contract,
        "new_contract": candidate.new_contract,
        "event_ts": candidate.event_ts.isoformat(),
        "reason": "PLAN_CREATE_FAILED",
        "detail": error,
    }
    dedup_key = (
        f"roll:plan_failed:{day.isoformat()}:{candidate.account_id}:{candidate.symbol}:"
        f"{candidate.old_contract}:{candidate.new_contract}"
    )
    try:
        async with database.session() as session:
            await _audit_once(
                session,
                action=AUDIT_PRECHECK_BLOCKED,
                dedup_key=dedup_key,
                detail=detail,
            )
            await _risk_once(
                session,
                rule=RISK_PLAN_FAILED,
                severity=RiskSeverity.HIGH,
                dedup_key=dedup_key,
                detail=detail,
            )
    except Exception as exc:  # noqa: BLE001 - 记录失败只留日志，继续其它候选
        logger.error(
            "换月计划失败事件写入失败 account=%s symbol=%s: %s",
            candidate.account_id,
            candidate.symbol,
            exc,
        )


async def record_detection_failure(day: date, error: str) -> None:
    """维护流程中的检测异常：写 P1 + 审计；DB 不可用时由调用方只记日志。"""
    detail: dict[str, Any] = {"account_id": None, "symbol": None, "error": error}
    dedup_key = f"roll:detection_failed:{day.isoformat()}"
    async with database.session() as session:
        await _audit_once(
            session,
            action=AUDIT_PRECHECK_BLOCKED,
            dedup_key=dedup_key,
            detail=detail,
        )
        await _risk_once(
            session,
            rule=RISK_DETECTION_FAILED,
            severity=RiskSeverity.HIGH,
            dedup_key=dedup_key,
            detail=detail,
        )


def _checked_dedup_key(day: date, mode: str) -> str:
    """检测水位 dedup_key；replay/preopen 独立水位，互不抑制 normal 检测。"""
    base = f"roll:checked:{day.isoformat()}"
    if mode == MODE_REPLAY:
        return f"{base}:replay"
    if mode == MODE_PREOPEN:
        return f"{base}:preopen"
    return base


async def _has_checked_watermark(day: date, mode: str) -> bool:
    """该交易日/模式是否已有检测水位（audit_log 幂等查询）。"""
    key = _checked_dedup_key(day, mode)
    async with database.session() as session:
        stmt = (
            select(AuditLog.id)
            .where(AuditLog.action == AUDIT_CHECKED, AuditLog.detail["dedup_key"].astext == key)
            .limit(1)
        )
        return (await session.execute(stmt)).first() is not None


async def _record_checked(day: date, mode: str, summary: dict[str, Any]) -> None:
    """写检测入口水位（同 day/mode 至多一次副作用）。"""
    detail: dict[str, Any] = {"account_id": None, "symbol": None, "mode": mode}
    keys = ("events", "planned", "reused", "manual", "failed", "observations", "errors")
    detail.update({key: int(summary.get(key, 0)) for key in keys})
    async with database.session() as session:
        await _audit_once(session, action=AUDIT_CHECKED, dedup_key=_checked_dedup_key(day, mode), detail=detail)


async def run_detection(
    day: date,
    *,
    refresh_ok: bool = True,
    event_path: str | None = None,
    mode: str = MODE_NORMAL,
    events: Sequence[ValidatedRollEvent] | None = None,
) -> dict[str, Any]:
    """检测并落计划入口；``mode=normal``（16:30 维护）或 ``preopen``（首段前 live）。

    ``mode="replay"`` 只写观察/审计、不创建计划；``events`` 显式传入时用于
    盘前实时事件，不读 validated 文件；同一 day/mode 已存在 ``roll.checked``
    水位时直接跳过（幂等）。``preopen`` 与 ``normal`` 水位独立，16:30 仍可兜底。
    """
    if mode not in DETECTION_MODES:
        raise ValidationError(f"未知换月检测模式 {mode!r}（只允许 {','.join(DETECTION_MODES)}）")
    summary: dict[str, Any] = {
        "day": day.isoformat(),
        "mode": mode,
        "checked": False,
        "events": 0,
        "planned": 0,
        "reused": 0,
        "manual": 0,
        "failed": 0,
        "observations": 0,
        "errors": 0,
    }
    if not refresh_ok:
        await _record_validated_unavailable(
            day=day, reason="REFRESH_FAILED", detail_text="16:30 换月映射刷新失败，保留旧文件，不判定"
        )
        summary["errors"] += 1
        return summary
    if await _has_checked_watermark(day, mode):
        logger.info("换月检测跳过（day=%s mode=%s 已有水位，幂等）", day.isoformat(), mode)
        return summary

    report: DetectionReport = await detect(day, event_path=event_path, events=events)
    summary["events"] = report.events_considered
    # 文件级 validated 不可用不算完成；单行/单 symbol 脏事件不阻断其它品种。
    watermark_ok = not any(err.startswith(("validated_missing:", "validated_invalid:")) for err in report.event_errors)
    if report.event_errors:
        summary["errors"] += len(report.event_errors)
        await _record_validated_unavailable(
            day=day, reason="VALIDATED_UNAVAILABLE", detail_text=";".join(report.event_errors)
        )
    emit_risk = mode != MODE_REPLAY
    if any(obs.reason in _RECOVERABLE_OBSERVATIONS for obs in report.observations):
        watermark_ok = False
    for observation in report.observations:
        await record_observation(observation, day=day, emit_risk=emit_risk)
        summary["observations"] += 1
    if mode == MODE_REPLAY:
        for candidate in report.candidates:
            await record_observation(
                RollObservation(
                    candidate.account_id,
                    candidate.symbol,
                    candidate.old_contract,
                    candidate.new_contract,
                    candidate.event_ts,
                    OBS_REPLAY_ONLY,
                    "replay only: no plan created",
                ),
                day=day,
                emit_risk=False,
            )
            summary["observations"] += 1
    else:
        detection_moment = now_cst()
        mode_trigger = _detection_trigger_source(mode)
        for candidate in report.candidates:
            abnormal_reason = _detection_abnormal_reason(mode, candidate.event_ts, detection_moment)
            # 单账号/品种异常不得中止整轮：记录失败事件后继续其它候选。
            try:
                outcome = await create_or_reuse_plan(
                    candidate,
                    trigger_source=mode_trigger,
                    abnormal_reason=abnormal_reason,
                )
            except Exception as exc:  # noqa: BLE001 - 隔离单候选异常，继续检测
                summary["failed"] += 1
                await record_plan_failure(candidate, str(exc), day=day)
                continue
            if outcome.reused:
                summary["reused"] += 1
            elif outcome.manual_required:
                summary["manual"] += 1
            else:
                summary["planned"] += 1
    if summary["failed"] > 0:
        watermark_ok = False
    if watermark_ok:
        await _record_checked(day, mode, summary)
        summary["checked"] = True
    else:
        logger.info(
            "换月检测未写水位（day=%s mode=%s：文件级事件错误/可恢复观察/候选失败，允许重判）",
            day.isoformat(),
            mode,
        )
    return summary


__all__ = [
    "ABNORMAL_PREOPEN_LATE",
    "ABNORMAL_PREOPEN_MISSED_FALLBACK",
    "AUDIT_CHECKED",
    "AUDIT_DEFERRED",
    "AUDIT_DETECTED",
    "AUDIT_MANUAL_REQUIRED",
    "AUDIT_OBSERVED",
    "AUDIT_PRECHECK_BLOCKED",
    "DETECTION_MODES",
    "MODE_NORMAL",
    "MODE_PREOPEN",
    "MODE_REPLAY",
    "OBS_REPLAY_ONLY",
    "PlanOutcome",
    "RISK_COST_UNKNOWN",
    "RISK_DETECTION_FAILED",
    "RISK_MANUAL_REQUIRED",
    "RISK_PLAN_FAILED",
    "RISK_PRECHECK_UNAVAILABLE",
    "RISK_REDUCED",
    "RISK_RETAINED",
    "RISK_VALIDATED_UNAVAILABLE",
    "CandidateEvaluation",
    "ERROR_FORBIDDEN",
    "ERROR_PLAN_EXISTS",
    "ERROR_PLAN_NOT_FOUND",
    "ERROR_PRECHECK_BLOCKED",
    "ERROR_STATE_INVALID",
    "RollError",
    "cancel_roll_plan",
    "create_manual_plan",
    "create_or_reuse_plan",
    "get_roll_plan",
    "list_roll_plans",
    "manual_resolve_roll_plan",
    "preview_manual_plan",
    "record_detection_failure",
    "record_observation",
    "record_plan_failure",
    "require_plan_access",
    "retry_roll_plan",
    "run_detection",
]
