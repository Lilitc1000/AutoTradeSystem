"""strategy_live_runtime 的纯函数/小型辅助。

只做无 I/O 的纯函数与请求解析；类型来自 ``strategy_live_runtime_types``。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol

from futures_trading.common.instrument import SHFE_LIKE_EXCHANGES

from .....common.beijing_time import to_cst
from .....common.instrument_registry import get_instrument
from .....common.market_data_dto import Bar
from .....common.types import ZERO, Price
from ....domain.strategy_contract import StrategyContractViolation, timeframe_minutes
from ....domain.universe import auto_runtime_config_for_plan, is_auto_universe
from ..backtest.ir_backtest import IrBacktestResult
from .strategy_ir_types import IrOwnership
from .strategy_live_runtime_types import (
    BAR_REJECT_FINAL_MISSING,
    BAR_REJECT_PARTIAL,
    BAR_REJECT_PROVISIONAL,
    OwnershipView,
)


def _local_naive(value: datetime) -> datetime:
    """aware → 本地 naive；naive 原样返回（视为已是本地时间）。"""
    if value.tzinfo is None:
        return value
    return to_cst(value).replace(tzinfo=None)


def _local_bar(bar: Bar) -> Bar:
    """bar 时间统一为本地 naive；naive bar 直接返回（零拷贝）。"""
    if bar.ts.tzinfo is None:
        return bar
    return replace(bar, ts=_local_naive(bar.ts))


def _latest_bar_source(
    sources: Mapping[tuple[str, str, datetime], str], symbol: str
) -> tuple[str | None, datetime | None]:
    """取该品种最近登记的 ``(source, bar_ts)``；未登记返回 ``(None, None)``。

    ``sources`` 是按写入顺序维护的 OrderedDict，尾部最新；遍历逆序取第一个
    匹配 symbol 的条目，保证 source 与 bar_ts 来自同一根 bar（不拼接）。
    """
    for (source_symbol, _timeframe, bar_ts), source in reversed(list(sources.items())):
        if source_symbol == symbol:
            return source, bar_ts
    return None, None


def _shift_bar(
    bar: Bar,
    *,
    offset: Decimal | None = None,
    factor: Decimal | None = None,
) -> Bar:
    """对单根 bar 做后复权平移并打 ``adj=True``（INV-ADJ-2）。

    ``offset``（difference：OHLC += gap）与 ``factor``（ratio：OHLC ×= 因子）
    二选一；平移后 high/low 大小关系不变（同加同乘正数），不变量不破坏。
    """
    if factor is not None:
        return replace(
            bar,
            open=Price(bar.open * factor),
            high=Price(bar.high * factor),
            low=Price(bar.low * factor),
            close=Price(bar.close * factor),
            adj=True,
            adj_factor=bar.adj_factor * factor,
        )
    assert offset is not None
    return replace(
        bar,
        open=Price(bar.open + offset),
        high=Price(bar.high + offset),
        low=Price(bar.low + offset),
        close=Price(bar.close + offset),
        adj=True,
    )


@dataclass(frozen=True)
class _LiveEvent:
    """CODE replay 的排序事件。"""

    close_ts: datetime
    phase_rank: int
    timeframe_minutes: int
    symbol: str
    rule_id: str
    kind: str
    bar: Bar


class _SignalRequest:
    """SDK 动作请求（父进程统一走 ownership/intent/风控）。

    ``lots``/``stop_loss``/``take_profit`` 来自 ``IntentAction``，必须全链路
    透传到 ``LiveIntent`` 与报单 payload；解析失败时 ``error`` 非空，调用方
    写 ``INTENT_REJECTED`` 而不是静默丢弃或回退默认手数。
    """

    __slots__ = (
        "action",
        "direction",
        "reason",
        "intent_id",
        "lots",
        "stop_loss",
        "take_profit",
        "kind",
        "trigger_price",
        "quantity",
        "symbol",
        "error",
        "limit_price",
        "ttl_bars",
        "client_order_id",
    )

    def __init__(
        self,
        *,
        action: str,
        direction: str | None = None,
        reason: str = "",
        intent_id: str | None = None,
        lots: str | int | None = None,
        stop_loss: Decimal | None = None,
        take_profit: Decimal | None = None,
        kind: str | None = None,
        trigger_price: Decimal | None = None,
        quantity: Decimal | None = None,
        symbol: str | None = None,
        error: str | None = None,
        limit_price: Decimal | None = None,
        ttl_bars: int | None = None,
        client_order_id: str | None = None,
    ) -> None:
        self.action = action
        self.direction = direction
        self.reason = reason
        self.intent_id = intent_id
        self.lots = lots
        self.stop_loss = stop_loss
        self.take_profit = take_profit
        self.kind = kind
        self.trigger_price = trigger_price
        self.quantity = quantity
        self.symbol = symbol
        self.error = error
        self.limit_price = limit_price
        self.ttl_bars = ttl_bars
        self.client_order_id = client_order_id


def _signal_request(item: Mapping[str, object]) -> _SignalRequest:
    """把 worker/父进程回传的声明动作解析成 ``_SignalRequest``。

    数值字段非法时把原因放进 ``error``（不抛异常拖垮整根 bar），由
    ``_handle_requests`` / ``_handle_protective_updates`` 统一写
    ``INTENT_REJECTED`` 事件。
    """
    error: str | None = None
    raw_error = item.get("error")
    if raw_error not in (None, ""):
        # SDK 参数非法的声明动作优先透传原因；父进程只拒绝该条。
        error = str(raw_error)

    def decimal_field(raw: object, name: str) -> Decimal | None:
        nonlocal error
        if raw in (None, ""):
            return None
        try:
            value = Decimal(str(raw))
        except (ArithmeticError, ValueError):
            error = error or f"{name} 不是合法数值：{raw!r}"
            return None
        if not value.is_finite():
            error = error or f"{name} 必须是有限数值：{raw!r}"
            return None
        return value

    action = str(item.get("action") or "").upper()
    raw_lots = item.get("lots")
    lots: str | int | None
    if raw_lots in (None, ""):
        lots = None
    elif isinstance(raw_lots, bool):
        lots = None
        error = error or "lots 只支持 'risk' 或正整数"
    elif isinstance(raw_lots, int):
        lots = raw_lots
    elif isinstance(raw_lots, str):
        lots = raw_lots.strip()
    else:
        lots = None
        error = error or "lots 只支持 'risk' 或正整数"

    raw_kind = item.get("kind")
    kind = str(raw_kind).strip().upper() if raw_kind not in (None, "") else None
    raw_symbol = item.get("symbol")
    symbol = str(raw_symbol).strip() if raw_symbol not in (None, "") else None
    if (
        kind is not None
        and action == "PROTECTIVE_UPDATE"
        and kind
        not in {
            "STOP_LOSS",
            "TAKE_PROFIT",
        }
    ):
        error = error or f"kind 只支持 STOP_LOSS/TAKE_PROFIT：{raw_kind!r}"
        kind = None
    trigger_price = decimal_field(item.get("trigger_price"), "trigger_price")
    if trigger_price is not None and trigger_price <= 0:
        error = error or "trigger_price 必须为正"
        trigger_price = None
    quantity = decimal_field(item.get("quantity"), "quantity")
    if quantity is not None and (quantity <= 0 or quantity != quantity.to_integral_value()):
        error = error or "quantity 必须为正整数"
        quantity = None
    if action == "PROTECTIVE_UPDATE":
        if not symbol:
            error = error or "PROTECTIVE_UPDATE 缺少 symbol"
        if kind is None:
            error = error or "PROTECTIVE_UPDATE 缺少合法 kind"
        if trigger_price is None and quantity is None:
            error = error or "PROTECTIVE_UPDATE 至少需要 trigger_price 或 quantity"
    limit_price = decimal_field(item.get("limit_price"), "limit_price")
    if limit_price is not None and limit_price <= 0:
        error = error or "limit_price 必须为正"
        limit_price = None
    raw_ttl = item.get("ttl_bars")
    ttl_bars: int | None = None
    if raw_ttl not in (None, ""):
        if isinstance(raw_ttl, bool):
            error = error or "ttl_bars 必须为正整数"
        elif isinstance(raw_ttl, int):
            ttl_bars = raw_ttl
        elif isinstance(raw_ttl, str) and raw_ttl.strip().isdigit():
            ttl_bars = int(raw_ttl.strip())
        else:
            error = error or "ttl_bars 必须为正整数"
        if ttl_bars is not None and ttl_bars <= 0:
            error = error or "ttl_bars 必须为正整数"
            ttl_bars = None
    raw_client_id = item.get("client_order_id")
    client_order_id = str(raw_client_id).strip() if raw_client_id not in (None, "") else None
    if client_order_id is not None and len(client_order_id) > 32:
        error = error or "client_order_id 长度不能超过 32"
        client_order_id = None
    if action == "OPEN_LIMIT":
        if limit_price is None:
            error = error or "OPEN_LIMIT 缺少合法 limit_price"
        if ttl_bars is None:
            error = error or "OPEN_LIMIT 缺少合法 ttl_bars"
        if client_order_id is None:
            error = error or "OPEN_LIMIT 缺少合法 client_order_id"
    if action == "CANCEL_ORDER" and client_order_id is None:
        error = error or "CANCEL_ORDER 缺少合法 client_order_id"
    return _SignalRequest(
        action=action,
        direction=(str(item["direction"]) if item.get("direction") is not None else None),
        reason=str(item.get("reason") or ""),
        intent_id=(str(item["intent_id"]) if item.get("intent_id") is not None else None),
        lots=lots,
        stop_loss=decimal_field(item.get("stop_loss"), "stop_loss"),
        take_profit=decimal_field(item.get("take_profit"), "take_profit"),
        kind=kind,
        trigger_price=trigger_price,
        quantity=quantity,
        symbol=symbol,
        error=error,
        limit_price=limit_price,
        ttl_bars=ttl_bars,
        client_order_id=client_order_id,
    )


def _protection_price_error(
    stop_loss: Decimal | None,
    take_profit: Decimal | None,
    direction: str,
    close: Decimal,
) -> str | None:
    """CODE 绝对保护价的方向/正数校验（不合法时拒绝开仓，避免立即触发）。"""
    if stop_loss is not None:
        if stop_loss <= ZERO:
            return "stop_loss 必须为正数"
        if direction == "LONG" and stop_loss >= close:
            return "多头 stop_loss 必须低于信号收盘价"
        if direction == "SHORT" and stop_loss <= close:
            return "空头 stop_loss 必须高于信号收盘价"
    if take_profit is not None:
        if take_profit <= ZERO:
            return "take_profit 必须为正数"
        if direction == "LONG" and take_profit <= close:
            return "多头 take_profit 必须高于信号收盘价"
        if direction == "SHORT" and take_profit >= close:
            return "空头 take_profit 必须低于信号收盘价"
    return None


def _is_shfe_symbol(symbol: str) -> bool:
    """品种是否 SHFE/INE；元数据缺失按 True（平仓禁止盲发通用 CLOSE）。"""
    try:
        return get_instrument(symbol).exchange in SHFE_LIKE_EXCHANGES
    except KeyError:
        return True


def bar_rejection_reason(bar: Bar) -> str | None:
    """行情门禁：返回拒绝原因；``None`` 表示可进入决策缓存。"""
    if bar.provisional:
        return BAR_REJECT_PROVISIONAL
    if bar.partial:
        return BAR_REJECT_PARTIAL
    if bar.final is not True:
        return BAR_REJECT_FINAL_MISSING
    return None


def _build_code_events(
    bars: Mapping[tuple[str, str], Sequence[Bar]],
    symbols: Sequence[str],
    evaluation_tfs: Sequence[str],
    execution_tf: str,
    entrypoints: Sequence[str],
) -> list[_LiveEvent]:
    """CODE replay 事件轴；排序键与设计 §5.1 一致。"""
    events: list[_LiveEvent] = []
    execution_minutes = timeframe_minutes(execution_tf)
    for (symbol, tf), items in bars.items():
        minutes = timeframe_minutes(tf)
        for bar in items:
            close_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
            events.append(_LiveEvent(close_ts, 0, minutes, symbol, "", "bar", bar))
            if tf == execution_tf:
                events.append(_LiveEvent(close_ts, 1, execution_minutes, symbol, "", "execution", bar))
    for rule_id in entrypoints:
        for symbol in symbols:
            for tf in evaluation_tfs:
                for bar in bars.get((symbol, tf), ()):
                    events.append(
                        _LiveEvent(
                            bar.ts + timedelta(minutes=bar.interval_minutes),
                            3,
                            timeframe_minutes(tf),
                            symbol,
                            rule_id,
                            "signal",
                            bar,
                        )
                    )
    events.sort(
        key=lambda event: (
            event.close_ts,
            event.phase_rank,
            event.timeframe_minutes,
            event.symbol,
            event.rule_id,
        )
    )
    return events


def _runtime_config_from_plan(plan: Mapping[str, object]) -> dict[str, object]:
    """从已校验 PLAN 复制执行调度快照（与 strategy_service 同口径）。

    auto_turnover：无 symbols 的 auto policy 调度快照；static：字节级保持原状。
    """
    universe = plan.get("universe")
    if is_auto_universe(universe):
        return dict(auto_runtime_config_for_plan(plan))
    symbols = (
        [str(symbol) for symbol in universe["symbols"]]
        if isinstance(universe, dict) and isinstance(universe.get("symbols"), list)
        else []
    )
    timeframes = plan.get("timeframes")
    evaluation: list[str] = []
    execution: str | None = None
    if isinstance(timeframes, dict):
        raw_eval = timeframes.get("evaluation")
        if isinstance(raw_eval, list):
            evaluation = [str(tf) for tf in raw_eval]
        if isinstance(timeframes.get("execution"), str):
            execution = str(timeframes["execution"])
    mode = "next_open"
    rules = plan.get("rules")
    if isinstance(rules, list) and rules and isinstance(rules[0], dict):
        execution_obj = rules[0].get("execution")
        if isinstance(execution_obj, dict) and isinstance(execution_obj.get("mode"), str):
            mode = str(execution_obj["mode"])
    return {
        "universe": {"mode": "symbols", "symbols": symbols},
        "evaluation_timeframes": evaluation,
        "execution_timeframe": execution,
        "mode": mode,
    }


def _plan_symbols(plan: Mapping[str, object]) -> list[str]:
    universe = plan.get("universe")
    if isinstance(universe, dict) and isinstance(universe.get("symbols"), list):
        return [str(symbol) for symbol in universe["symbols"]]
    return []


def _runtime_text(config: Mapping[str, object], primary: str, legacy: str) -> str:
    value = config.get(primary) or config.get(legacy)
    if not isinstance(value, str) or not value:
        raise StrategyContractViolation("PLAN_INVALID", f"runtime_config 缺少 {primary}，无法确定执行周期")
    return value


def _runtime_list(config: Mapping[str, object], primary: str, legacy: str) -> list[str]:
    value = config.get(primary) or config.get(legacy)
    if not isinstance(value, list) or not value:
        raise StrategyContractViolation("PLAN_INVALID", f"runtime_config 缺少 {primary}，无法确定评估周期")
    return [str(item) for item in value]


def _resolved_params(params: Mapping[str, object], schema: Mapping[str, object]) -> dict[str, object]:
    resolved = {
        key: value.get("default") for key, value in schema.items() if isinstance(value, dict) and "default" in value
    }
    resolved.update(params)
    return resolved


def _ownership_views(
    ownership: Mapping[str, IrOwnership],
) -> dict[str, OwnershipView]:
    return {
        symbol: OwnershipView(
            symbol=symbol,
            contract=item.contract,
            rule_id=item.rule_id,
            direction=item.direction,
            opened_qty=item.opened_qty,
            remaining_qty=item.remaining_qty,
            acquired_at=item.acquired_at,
        )
        for symbol, item in ownership.items()
        if item.released_at is None
    }


def _string_dict(value: object) -> dict[str, Any]:
    """只接受 JSON 对象（str 键）；调用方已在契约层校验类型。"""
    if not isinstance(value, dict):
        return {}
    return {str(key): item for key, item in value.items()}


def _entrypoint_map(value: object) -> dict[str, str]:
    if not isinstance(value, dict) or not value:
        raise StrategyContractViolation("CODE_INVALID", "CODE 版本缺少 code.entrypoints 映射")
    mapped: dict[str, str] = {}
    for key, class_name in value.items():
        rule_id = str(key).strip()
        name = str(class_name or "").strip()
        if not rule_id or not name:
            raise StrategyContractViolation("CODE_INVALID", "code.entrypoints 的 rule_id 与类名都不能为空")
        mapped[rule_id] = name
    return mapped


class _ReplayRuntime(Protocol):
    """replay 所需的最小运行时视图（结构性类型，避免反向 import IR 核心）。"""

    def replay(self, **kwargs: Any) -> IrBacktestResult: ...


def replay_ir(
    runtime: _ReplayRuntime,
    *,
    progress_callback: Callable[[int], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> IrBacktestResult:
    """IR replay：复用回测事件引擎（sandbox 用 bar.open 撮合）。"""
    return runtime.replay(progress_callback=progress_callback, cancel_check=cancel_check)
