"""策略实例状态查询响应组装。

只读：优先使用 Redis 当前态，miss/损坏/异常回源 DB；两种来源输出结构一致。
顶层元数据始终以 DB 为准，symbols 提供每品种 phase/reason/持仓/更新时间。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select

from .....common.errors import ValidationError
from ....infrastructure.persistence.database import database
from ....infrastructure.persistence.models import (
    Strategy,
    StrategyInstance,
    StrategyOrderIntent,
    StrategyPositionOwnership,
    StrategyStateEvent,
    StrategySymbolState,
)
from ..intent import INTENT_ACTIVE_STATUSES
from ..live.strategy_runtime_state import read_runtime_state
from .dto import instance_universe
from .service import (
    STATE_EVENT_LIMIT_MAX,
    STATE_EVENT_SCHEMA_VERSION,
    _event_dict,
    _instance_rule_ids,
    _load_instance_with_strategy,
    _local_iso,
    _ownership_dict,
    _position_dict,
    _state_text,
)


def _latest_last_bar_value(last_bars: Any) -> Any:
    """取 ``last_bars``（DB JSON，值为 ISO 字符串）中最新时间戳；空返回 None。"""
    if not isinstance(last_bars, dict):
        return None
    values = [value for value in last_bars.values() if value]
    return max(values, key=str) if values else None


def _instance_state_payload(
    instance: StrategyInstance,
    strategy: Strategy,
    states: list[StrategySymbolState],
    ownership_rows: list[StrategyPositionOwnership],
    *,
    symbol: str | None = None,
) -> dict[str, Any]:
    """构造 ``GET .../state`` 响应：每品种 phase/reason/持仓/更新时间 + declared。"""
    rule_ids_by_symbol = _instance_rule_ids(instance)
    universe = instance_universe(instance)
    state_by_rule = {(row.symbol, row.rule_id or ""): row for row in states}
    ownership_by_symbol = {row.symbol: row for row in ownership_rows}
    if symbol is not None:
        wanted = [symbol]
    else:
        extra_symbols = sorted(
            ({row.symbol for row in states} | {row.symbol for row in ownership_rows}) - set(universe)
        )
        wanted = [*universe, *extra_symbols]
    symbols: dict[str, Any] = {}
    for current_symbol in wanted:
        rule_ids = list(rule_ids_by_symbol.get(current_symbol, []))
        for row in states:
            if row.symbol == current_symbol and (row.rule_id or "") not in rule_ids:
                rule_ids.append(row.rule_id or "")
        rules: dict[str, Any] = {}
        declared: dict[str, bool] = {}
        updated_values: list[datetime] = []
        last_bars: dict[str, Any] = {}
        data_gap = False
        for rule_id in rule_ids:
            rule_state = state_by_rule.get((current_symbol, rule_id))
            rule_last_bars = (
                dict(rule_state.last_bars) if rule_state is not None and isinstance(rule_state.last_bars, dict) else {}
            )
            entry = {
                "machine_state": rule_state.machine_state if rule_state is not None else None,
                "phase": rule_state.phase if rule_state is not None else None,
                "reason": rule_state.reason if rule_state is not None else None,
                "error_state": rule_state.error_state if rule_state is not None else "NORMAL",
                "data_gap": bool(rule_state.data_gap) if rule_state is not None else False,
                "last_bars": rule_last_bars,
                "last_event_seq": (int(rule_state.last_event_seq or 0) if rule_state is not None else 0),
                "updated_at": (_local_iso(rule_state.updated_at) if rule_state is not None else None),
                # CTP-E 观测字段：DB 只持久化 state/last_bars，不保存 bar source
                # 与运行期阻断；回源时如实给 null，不伪造（真实值优先取 Redis）。
                "last_bar_source": None,
                "last_bar_ts": _latest_last_bar_value(rule_last_bars),
                "bar_blocked_reason": None,
            }
            for field in ("machine_state", "phase", "reason"):
                if entry[field] is None:
                    declared[f"{rule_id}.{field}"] = False
            for field in ("last_bar_source", "last_bar_ts"):
                if entry[field] is None:
                    declared[f"{rule_id}.{field}"] = False
            rules[rule_id] = entry
            if rule_state is not None:
                data_gap = data_gap or bool(rule_state.data_gap)
                updated_values.append(rule_state.updated_at)
                if isinstance(rule_state.last_bars, dict):
                    for timeframe, bar_ts in rule_state.last_bars.items():
                        last_bars.setdefault(str(timeframe), bar_ts)
        ownership_row = ownership_by_symbol.get(current_symbol)
        if ownership_row is not None:
            updated_values.append(ownership_row.updated_at)
        item: dict[str, Any] = {
            "ownership": _ownership_dict(ownership_row),
            "position": _position_dict(ownership_row),
            "data_gap": data_gap,
            "last_bars": last_bars,
            "last_bar_source": None,
            "last_bar_ts": _latest_last_bar_value(last_bars),
            "bar_blocked_reason": None,
            "rules": rules,
            "declared": declared,
            "updated_at": _local_iso(max(updated_values) if updated_values else None),
        }
        # 单规则品种额外给顶层 phase/reason（前端表格“当前阶段/原因”列）；
        # 多规则时阶段按规则独立（INV-RT-06），不得用一条全局阶段代表品种。
        if len(rules) == 1:
            only_rule = next(iter(rules.values()))
            item["phase"] = only_rule["phase"]
            item["reason"] = only_rule["reason"]
        symbols[current_symbol] = item
    return {
        **_state_base_payload(instance, strategy),
        "source": "db",
        "symbols": symbols,
    }


def _state_base_payload(instance: StrategyInstance, strategy: Strategy) -> dict[str, Any]:
    """状态 API 顶层元数据（DB 权威）；``symbols`` 由 Redis 或 DB 填充。"""
    return {
        "instance_id": instance.instance_id,
        "strategy_id": strategy.strategy_id,
        "schema_version": STATE_EVENT_SCHEMA_VERSION,
        "status": instance.status,
        "runtime_kind": instance.runtime_kind,
        "plan_source": (instance.plan_snapshot.get("source") if isinstance(instance.plan_snapshot, dict) else None),
        "last_event_seq": int(instance.last_event_seq or 0),
        "heartbeat_at": _local_iso(instance.last_heartbeat_at),
        "updated_at": _local_iso(instance.updated_at),
    }


def _with_observability_fields(item: Any) -> Any:
    """为旧版/手工写入的 Redis 品种 payload 补齐 CTP-E 观测字段（不改原对象）。

    这些字段只用于展示；旧缓存缺字段时补 ``None``，避免同一 API 在不同
    ``source`` 下响应结构漂移。``bar_blocked_reason=None`` 表示无阻断。
    """
    if not isinstance(item, dict):
        return item
    normalized = dict(item)
    for field in ("last_bar_source", "last_bar_ts", "bar_blocked_reason"):
        normalized.setdefault(field, None)
    rules = normalized.get("rules")
    if isinstance(rules, dict):
        normalized["rules"] = {
            rule_id: (
                {
                    **entry,
                    "last_bar_source": entry.get("last_bar_source"),
                    "last_bar_ts": entry.get("last_bar_ts"),
                    "bar_blocked_reason": entry.get("bar_blocked_reason"),
                }
                if isinstance(entry, dict)
                else entry
            )
            for rule_id, entry in rules.items()
        }
    return normalized


def _cached_state_payload(
    instance: StrategyInstance,
    strategy: Strategy,
    cached: dict[str, Any],
    *,
    symbol: str | None,
) -> dict[str, Any]:
    """Redis 当前态 → 与 DB 同结构的响应（``source=redis``）。

    顶层 status/runtime_kind/心跳仍取 DB（权威）；symbols/phase/position 来自
    supervisor 最近一次 flush。Redis miss 时调用方回源 DB。
    """
    cached_symbols = cached.get("symbols")
    raw_symbols = dict(cached_symbols) if isinstance(cached_symbols, dict) else {}
    symbols = {key: _with_observability_fields(value) for key, value in raw_symbols.items()}
    if symbol is not None:
        item = symbols.get(symbol)
        symbols = {symbol: item} if item is not None else {}
    return {
        **_state_base_payload(instance, strategy),
        "source": "redis",
        "symbols": symbols,
    }


async def get_instance_state(
    instance_id: str,
    *,
    strategy_id: str | None = None,
    symbol: str | None = None,
    owner_id: int | None = None,
    is_admin: bool = True,
) -> dict[str, Any]:
    """实例当前态：每品种 phase/reason/持仓/更新时间；未声明字段给 declared=false。"""
    if symbol is not None:
        symbol = _state_text(symbol, "symbol", max_length=32)
    async with database.session() as session:
        instance, strategy = await _load_instance_with_strategy(
            session,
            instance_id,
            strategy_id=strategy_id,
            owner_id=owner_id,
            is_admin=is_admin,
        )
        # 优先读 Redis 当前态；miss/损坏/Redis 异常回源 DB（source=db）。
        cached = await read_runtime_state(instance_id)
        if cached is not None:
            cached_symbols = cached.get("symbols")
            if isinstance(cached_symbols, dict) and (
                (symbol is None and cached_symbols) or (symbol is not None and symbol in cached_symbols)
            ):
                return _cached_state_payload(instance, strategy, cached, symbol=symbol)
        stmt = select(StrategySymbolState).where(StrategySymbolState.instance_id == instance_id)
        if symbol is not None:
            stmt = stmt.where(StrategySymbolState.symbol == symbol)
        states = list(
            (await session.execute(stmt.order_by(StrategySymbolState.symbol, StrategySymbolState.rule_id)))
            .scalars()
            .all()
        )
        ownership_stmt = select(StrategyPositionOwnership).where(
            StrategyPositionOwnership.instance_id == instance_id,
            StrategyPositionOwnership.released_at.is_(None),
        )
        if symbol is not None:
            ownership_stmt = ownership_stmt.where(StrategyPositionOwnership.symbol == symbol)
        ownership_rows = list(
            (await session.execute(ownership_stmt.order_by(StrategyPositionOwnership.symbol))).scalars().all()
        )
        return _instance_state_payload(instance, strategy, states, ownership_rows, symbol=symbol)


async def list_instance_events(
    instance_id: str,
    *,
    strategy_id: str | None = None,
    symbol: str | None = None,
    event_type: str | None = None,
    limit: int = 200,
    since_seq: int = 0,
    owner_id: int | None = None,
    is_admin: bool = True,
) -> dict[str, Any]:
    """实例状态事件时间线：按 ``seq`` 升序，支持 symbol/type/增量分页。"""
    if limit < 1:
        raise ValidationError("limit 必须为正")
    limit = min(limit, STATE_EVENT_LIMIT_MAX)
    if since_seq < 0:
        raise ValidationError("since_seq 不能为负")
    if symbol is not None:
        symbol = _state_text(symbol, "symbol", max_length=32)
    if event_type is not None:
        event_type = _state_text(event_type, "event_type", max_length=40).upper()
    async with database.session() as session:
        await _load_instance_with_strategy(
            session,
            instance_id,
            strategy_id=strategy_id,
            owner_id=owner_id,
            is_admin=is_admin,
        )
        stmt = select(StrategyStateEvent).where(
            StrategyStateEvent.instance_id == instance_id,
            StrategyStateEvent.seq > since_seq,
        )
        if symbol is not None:
            stmt = stmt.where(StrategyStateEvent.symbol == symbol)
        if event_type is not None:
            stmt = stmt.where(StrategyStateEvent.event_type == event_type)
        rows = list((await session.execute(stmt.order_by(StrategyStateEvent.seq).limit(limit + 1))).scalars().all())
        has_more = len(rows) > limit
        items = rows[:limit]
        return {
            "items": [_event_dict(row) for row in items],
            "has_more": has_more,
            "next_seq": int(items[-1].seq) if items else since_seq,
        }


def _resting_decimal_text(value: Any) -> str | None:
    """Numeric(20,8) → 规范十进制字符串（3490.00000000 → 3490），避免 API 噪声。"""
    if value is None:
        return None
    text = format(value.normalize(), "f")
    return "0" if text in {"-0", "+0"} else text


def _resting_order_dict(row: StrategyOrderIntent) -> dict[str, Any]:
    """B-02 P2c：活动 resting LIMIT 的只读 API 投影（不暴露内部重试细节）。"""
    return {
        "intent_id": row.intent_id,
        "intent_key": row.intent_key,
        "rule_id": row.rule_id,
        "symbol": row.symbol,
        "contract": row.contract,
        "direction": row.direction,
        "action": row.action,
        "order_kind": row.order_kind,
        "status": row.status,
        "quantity_mode": row.quantity_mode,
        "requested_lots": row.requested_lots,
        "limit_price": _resting_decimal_text(row.limit_price),
        "ttl_bars": row.ttl_bars,
        "ttl_remaining": row.ttl_remaining,
        "client_order_id": row.client_order_id,
        "order_ids": row.order_ids,
        "cancel_requested_at": _local_iso(row.cancel_requested_at),
        "cancel_reason": row.cancel_reason,
        "error_code": row.error_code,
        "reason": row.reason,
        "signal_bar_close_ts": _local_iso(row.signal_bar_close_ts),
        "signal_bar_close": _resting_decimal_text(row.signal_bar_close),
        "signal_timeframe": row.signal_timeframe,
        "execution_timeframe": row.execution_timeframe,
        "execution_open_ts": _local_iso(row.execution_open_ts),
        "bar_source": row.bar_source,
        "created_at": _local_iso(row.created_at),
        "updated_at": _local_iso(row.updated_at),
    }


async def list_instance_resting_orders(
    instance_id: str,
    *,
    strategy_id: str | None = None,
    symbol: str | None = None,
    owner_id: int | None = None,
    is_admin: bool = True,
) -> dict[str, Any]:
    """实例当前活动 resting LIMIT 挂单（PENDING/EXECUTING/UNKNOWN，按创建倒序）。

    只读 DB 权威表；终态挂单不在此列表（由事件时间线/恢复记录审计）。
    越权/实例不存在统一 ValidationError → 路由 404，不泄露存在性。
    """
    if symbol is not None:
        symbol = _state_text(symbol, "symbol", max_length=32)
    async with database.session() as session:
        instance, strategy = await _load_instance_with_strategy(
            session,
            instance_id,
            strategy_id=strategy_id,
            owner_id=owner_id,
            is_admin=is_admin,
        )
        stmt = select(StrategyOrderIntent).where(
            StrategyOrderIntent.instance_id == instance_id,
            StrategyOrderIntent.order_kind == "RESTING_LIMIT",
            StrategyOrderIntent.status.in_(INTENT_ACTIVE_STATUSES),
        )
        if symbol is not None:
            stmt = stmt.where(StrategyOrderIntent.symbol == symbol)
        rows = list(
            (
                await session.execute(
                    stmt.order_by(StrategyOrderIntent.created_at.desc(), StrategyOrderIntent.id.desc()).limit(200)
                )
            )
            .scalars()
            .all()
        )
        return {
            "instance_id": instance_id,
            "strategy_id": strategy.strategy_id,
            "items": [_resting_order_dict(row) for row in rows],
            "count": len(rows),
        }
