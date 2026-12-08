"""策略实例状态事件与品种状态服务层写入。

本模块负责状态事件的 seq 分配、phase/reason 当前态更新，以及 risk_limits
补冻结；所有写入都要求调用方已持有实例行锁（seq 单调性依赖行锁）。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...common.beijing_time import to_cst
from ...common.errors import ValidationError
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import (
    Strategy,
    StrategyInstance,
    StrategyPositionOwnership,
    StrategyStateEvent,
    StrategySymbolState,
    StrategyVersion,
)
from .risk_protection import RiskConfigError, freeze_risk_limits, parse_risk_config
from .strategy_dto import fmt_decimal
from .strategy_instance_query import _ensure_access, _get_instance_row
from .strategy_state_dto import instance_universe

# B8-D：实例监控可观测契约（设计 §8.1/§8.4）。时间输出统一 +08:00；
# DB 列是 timestamptz，读出的 aware datetime 必须 astimezone 后再 isoformat，
# 不能对 naive 时间“+8 小时”（AGENTS 硬性约定 #1）。
STATE_EVENT_SCHEMA_VERSION = 1
STATE_EVENT_SEVERITIES = ("INFO", "WARNING", "ERROR", "P0")
STATE_EVENT_LIMIT_MAX = 1000
# 保持与原 strategy_service 相同的 logger 名，避免拆分改变日志路由。
logger = logging.getLogger("futures_trading.trading.application.strategy_service")


def _local_iso(value: datetime | None) -> str | None:
    """DB/运行时时间 → 带 +08:00 的 ISO 字符串。

    timestamptz 读出为 aware datetime，必须 ``astimezone``；naive 时间按项目
    本地时区（容器 ``TZ=Asia/Shanghai``）补 tzinfo，禁止再手工 +8 小时。
    """
    if value is None:
        return None
    return to_cst(value).isoformat()


def _normalize_event_ts(value: datetime | None) -> datetime:
    """事件时间统一存 UTC aware；naive 输入按本地时区解释（BAR 时间同口径）。"""
    if value is None:
        return datetime.now(UTC)
    return to_cst(value).astimezone(UTC)


def _state_text(
    value: object,
    name: str,
    *,
    max_length: int,
    allow_empty: bool = False,
) -> str:
    """状态/事件字符串参数校验（长度上限防止写放大与前端排版溢出）。"""
    if not isinstance(value, str):
        raise ValidationError(f"{name} 必须是字符串")
    text = value.strip()
    if not text and not allow_empty:
        raise ValidationError(f"{name} 不能为空")
    if len(text) > max_length:
        raise ValidationError(f"{name} 长度不能超过 {max_length}")
    return text


async def _load_instance_with_strategy(
    session: AsyncSession,
    instance_id: str,
    *,
    strategy_id: str | None,
    owner_id: int | None,
    is_admin: bool,
    for_update: bool = False,
) -> tuple[StrategyInstance, Strategy]:
    """加载实例 + 所属策略并做 owner/admin 校验；越权/不存在统一抛校验错误。"""
    instance = await _get_instance_row(session, instance_id, for_update=for_update)
    strategy = cast(Strategy | None, await session.get(Strategy, instance.strategy_pk))
    if strategy is None:
        raise ValidationError(f"策略实例 {instance_id} 的策略不存在")
    if strategy_id is not None and strategy.strategy_id != strategy_id:
        raise ValidationError(f"策略实例 {instance_id} 不属于策略 {strategy_id}")
    owner = strategy.owner_id if strategy.owner_id is not None else instance.owner_id
    _ensure_access(owner, owner_id, is_admin)
    return instance, strategy


async def _load_symbol_state(
    session: AsyncSession,
    instance_id: str,
    symbol: str,
    rule_id: str,
    *,
    for_update: bool = False,
) -> StrategySymbolState | None:
    stmt = select(StrategySymbolState).where(
        StrategySymbolState.instance_id == instance_id,
        StrategySymbolState.symbol == symbol,
        StrategySymbolState.rule_id == rule_id,
    )
    if for_update:
        stmt = stmt.with_for_update()
    return cast(StrategySymbolState | None, (await session.execute(stmt)).scalar_one_or_none())


async def _append_state_event_in_session(
    session: AsyncSession,
    instance: StrategyInstance,
    event_type: str,
    *,
    symbol: str | None = None,
    rule_id: str | None = None,
    timeframe: str | None = None,
    severity: str = "INFO",
    ts: datetime | None = None,
    bar_close_ts: datetime | None = None,
    account_id: int | None = None,
    payload: dict[str, Any] | None = None,
    reason: str | None = None,
) -> StrategyStateEvent:
    """在既有事务内分配实例 ``seq`` 并写状态事件（append-only，无 TTL）。

    调用方必须已对实例行 ``FOR UPDATE``：``seq`` 的单调性依赖同一行锁，
    跨重启不重置（INV-OBS-01）。
    """
    seq = int(instance.last_event_seq or 0) + 1
    instance.last_event_seq = seq
    event = StrategyStateEvent(
        instance_id=instance.instance_id,
        seq=seq,
        event_type=event_type,
        severity=severity,
        ts=_normalize_event_ts(ts),
        bar_close_ts=_normalize_event_ts(bar_close_ts) if bar_close_ts is not None else None,
        symbol=symbol,
        rule_id=rule_id,
        timeframe=timeframe,
        # 设计 §8.1：无绑定账号的历史事件允许 null；新事件优先用实例绑定账号。
        account_id=account_id if account_id is not None else instance.account_id,
        schema_version=STATE_EVENT_SCHEMA_VERSION,
        payload=dict(payload or {}),
        reason=reason,
    )
    session.add(event)
    await session.flush()
    return event


def _event_dict(row: StrategyStateEvent) -> dict[str, Any]:
    """事件 ORM → 设计 §8.1 事件 schema（时间统一 +08:00）。"""
    payload = row.payload if isinstance(row.payload, dict) else {}
    return {
        "schema_version": int(row.schema_version),
        "instance_id": row.instance_id,
        "seq": int(row.seq),
        "event_type": row.event_type,
        "severity": row.severity,
        "ts": _local_iso(row.ts),
        "bar_close_ts": _local_iso(row.bar_close_ts),
        "symbol": row.symbol,
        "rule_id": row.rule_id,
        "timeframe": row.timeframe,
        "account_id": row.account_id,
        "payload": dict(payload),
        "reason": row.reason,
    }


async def append_state_event(
    instance_id: str,
    event_type: str,
    *,
    symbol: str | None = None,
    rule_id: str | None = None,
    timeframe: str | None = None,
    severity: str = "INFO",
    ts: datetime | None = None,
    bar_close_ts: datetime | None = None,
    account_id: int | None = None,
    payload: dict[str, Any] | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """B8-C 前置：通用状态事件写入接口（B8-D 本批不接实盘运行时）。

    只做参数校验、``seq`` 分配与落库；交易/风控语义由调用方决定。开仓前
    必须等本函数提交成功（INV-OBS-04 fail-closed）。
    """
    event_type = _state_text(event_type, "event_type", max_length=40).upper()
    severity = _state_text(severity, "severity", max_length=8).upper()
    if severity not in STATE_EVENT_SEVERITIES:
        raise ValidationError(f"severity 只能是 {'/'.join(STATE_EVENT_SEVERITIES)}")
    if symbol is not None:
        symbol = _state_text(symbol, "symbol", max_length=32)
    if rule_id is not None:
        rule_id = _state_text(rule_id, "rule_id", max_length=64)
    if timeframe is not None:
        timeframe = _state_text(timeframe, "timeframe", max_length=8)
    if reason is not None:
        reason = _state_text(reason, "reason", max_length=2000, allow_empty=True)
    if payload is not None and not isinstance(payload, dict):
        raise ValidationError("payload 必须是 JSON 对象")
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id, for_update=True)
        event = await _append_state_event_in_session(
            session,
            instance,
            event_type,
            symbol=symbol,
            rule_id=rule_id,
            timeframe=timeframe,
            severity=severity,
            ts=ts,
            bar_close_ts=bar_close_ts,
            account_id=account_id,
            payload=payload,
            reason=reason,
        )
        return _event_dict(event)


async def set_symbol_phase(
    instance_id: str,
    symbol: str,
    phase: str,
    *,
    rule_id: str,
    reason: str | None = None,
    timeframe: str | None = None,
    bar_close_ts: datetime | None = None,
    account_id: int | None = None,
) -> dict[str, Any]:
    """SDK v2 ``set_phase`` 的服务层写入（B8-C 接线前先固化契约）。

    更新 ``strategy_symbol_states.phase`` 并写 ``PHASE_CHANGED`` 事件；
    ``phase`` 只影响用户可见阶段，不改变命名状态机。返回写入的事件。
    """
    symbol = _state_text(symbol, "symbol", max_length=32)
    rule_id = _state_text(rule_id, "rule_id", max_length=64)
    phase = _state_text(phase, "phase", max_length=64)
    if reason is not None:
        reason = _state_text(reason, "reason", max_length=2000, allow_empty=True)
    if timeframe is not None:
        timeframe = _state_text(timeframe, "timeframe", max_length=8)
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id, for_update=True)
        state = await _load_symbol_state(
            session, instance_id, symbol, rule_id, for_update=True
        )
        previous = state.phase if state is not None else None
        if state is None:
            state = StrategySymbolState(
                instance_id=instance_id,
                symbol=symbol,
                rule_id=rule_id,
                state={},
                last_bars={},
                cooldown={},
                data_gap=False,
                error_state="NORMAL",
                last_event_seq=0,
            )
            session.add(state)
        state.phase = phase
        if reason:
            state.reason = reason
        state.updated_at = datetime.now(UTC)
        payload: dict[str, Any] = {"from": previous, "to": phase}
        if reason:
            payload["reason"] = reason
        event = await _append_state_event_in_session(
            session,
            instance,
            "PHASE_CHANGED",
            symbol=symbol,
            rule_id=rule_id,
            timeframe=timeframe,
            bar_close_ts=bar_close_ts,
            account_id=account_id,
            payload=payload,
            reason=reason or None,
        )
        state.last_event_seq = event.seq
        return _event_dict(event)


async def set_symbol_reason(
    instance_id: str,
    symbol: str,
    reason: str,
    *,
    rule_id: str,
) -> dict[str, Any]:
    """SDK v2 ``set_reason`` 的服务层写入：更新当前原因，不产生交易/事件。

    设计 §8.1.1 的 v1 事件清单没有 ``REASON_CHANGED``，本接口不发明事件类型；
    reason 的当前态落在 ``strategy_symbol_states.reason``，历史由后续 intent/
    状态事件携带的 ``reason`` 承担。
    """
    symbol = _state_text(symbol, "symbol", max_length=32)
    rule_id = _state_text(rule_id, "rule_id", max_length=64)
    reason = _state_text(reason, "reason", max_length=2000)
    async with database.session() as session:
        await _get_instance_row(session, instance_id, for_update=True)
        state = await _load_symbol_state(
            session, instance_id, symbol, rule_id, for_update=True
        )
        if state is None:
            state = StrategySymbolState(
                instance_id=instance_id,
                symbol=symbol,
                rule_id=rule_id,
                state={},
                last_bars={},
                cooldown={},
                data_gap=False,
                error_state="NORMAL",
                last_event_seq=0,
            )
            session.add(state)
        state.reason = reason
        state.updated_at = datetime.now(UTC)
        return {
            "instance_id": instance_id,
            "symbol": symbol,
            "rule_id": rule_id,
            "reason": reason,
            "updated_at": _local_iso(state.updated_at),
        }


def _instance_rule_ids(instance: StrategyInstance) -> dict[str, list[str]]:
    """按品种列出 PLAN 规则 id（IR 规则级 ``symbols`` 子集生效）。

    PLAN 是展示骨架（INV-OBS-08）：即使某规则尚无状态行，也要在监控里显示
    “未声明”，不得因缺 state 就隐藏规则。
    """
    plan = instance.plan_snapshot if isinstance(instance.plan_snapshot, dict) else {}
    raw_plan_rules: list[Any] = []
    plan_rules_value = plan.get("rules")
    if isinstance(plan_rules_value, list):
        raw_plan_rules = plan_rules_value
    plan_rule_ids = [
        str(rule["id"])
        for rule in raw_plan_rules
        if isinstance(rule, dict) and rule.get("id") is not None
    ]
    ir = instance.ir_snapshot if isinstance(instance.ir_snapshot, dict) else {}
    raw_ir_rules: list[Any] = []
    ir_rules_value = ir.get("rules")
    if isinstance(ir_rules_value, list):
        raw_ir_rules = ir_rules_value
    rule_symbols: dict[str, set[str] | None] = {}
    for rule in raw_ir_rules:
        if not isinstance(rule, dict) or rule.get("id") is None:
            continue
        raw_symbols = rule.get("symbols")
        rule_symbols[str(rule["id"])] = (
            {str(symbol) for symbol in raw_symbols} if isinstance(raw_symbols, list) else None
        )
    result: dict[str, list[str]] = {}
    for symbol in instance_universe(instance):
        ids: list[str] = []
        for rule_id in plan_rule_ids:
            allowed = rule_symbols.get(rule_id)
            if allowed is None or symbol in allowed:
                ids.append(rule_id)
        result[symbol] = ids
    return result


def _ownership_dict(row: StrategyPositionOwnership | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "account_id": row.account_id,
        "symbol": row.symbol,
        "contract": row.contract,
        "rule_id": row.rule_id,
        "direction": row.direction,
        "opened_qty": fmt_decimal(row.opened_qty),
        "remaining_qty": fmt_decimal(row.remaining_qty),
        "acquired_at": _local_iso(row.acquired_at),
        "release_reason": row.release_reason,
    }


def _position_dict(row: StrategyPositionOwnership | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "contract": row.contract,
        "direction": row.direction,
        "quantity": fmt_decimal(row.remaining_qty),
        "rule_id": row.rule_id,
    }


async def ensure_risk_limits_frozen(
    session: AsyncSession, instance: StrategyInstance
) -> None:
    """risk_limits 为 NULL 时一次性冻结绑定版本（升级前 RUNNING 遗留）。

    - 只补 NULL，绝不重写已有快照（INV-R10-2）；
    - 无版本绑定的历史实例按默认 30%/90% 冻结；
    - 历史版本配置非法时不写快照，仅告警，出口后续按 R10_DATA_UNAVAILABLE
      fail-closed（不在恢复链路抛异常拖垮实例）。
    """
    if instance.risk_limits is not None:
        return
    version = (
        await session.get(StrategyVersion, instance.strategy_version_pk)
        if instance.strategy_version_pk is not None
        else None
    )
    try:
        config = parse_risk_config(version.params if version is not None else {})
    except RiskConfigError as exc:
        logger.warning(
            "实例 %s 绑定版本风控配置非法，无法补冻结: %s",
            instance.instance_id,
            exc.message,
        )
        return
    instance.risk_limits = freeze_risk_limits(
        config, version=int(version.version) if version is not None else None
    )
