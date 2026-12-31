"""盘前/首段前实时换月检测。

背景：换月事实表改为 TQ 主力连续映射（main_contract_history）后，主力合约
在交易日 D 首段开始前即可从 TQ 实时快照得到。本模块在每个交易日首段前
（夜盘 20:xx、日盘/CFFEX 08:xx–09:xx）用“实时主力快照 vs 前一交易日
历史主力映射”生成当日换月事件，调用 ``run_detection(mode="preopen")`` 在
首根 bar 之前建计划；执行器沿用既有目标 bar 逻辑，在首根 bar 执行，与回测
``TradingDayFirstBarScheduler`` 对齐。

预防漏检：
- 节假日/节前无夜盘时，交易日首段是日盘 09:00/09:30，不能沿用“前一交易日
  21:00”的夜盘锚点；按前一交易日与目标交易日的日期间隔判断夜盘是否存在。
- 首段前 35 分钟至首段后 5 分钟均保持检测（``PREOPEN_GRACE``）：若 TQ 快照
  在开盘瞬间才切到新主力、或 CTP 快照在 20:55 重连后才就绪，仍能在首段窗口
  内建计划并由执行器立即执行；此时计划会带 ``abnormal_reason`` 标记。

约束：
- 提前窗口只用 TQ 实时快照作为新主力（不回落本地配置/规则），快照缺失则跳过。
- 只处理“下一根可交易 1m bar 是目标交易日首根”或“刚进入首段 5 分钟窗口”
  的品种，避免日盘收盘前误判夜盘品种的当日主力。
- 水位使用 ``MODE_PREOPEN``，与 normal 独立；创建计划仍复用同一
  ``create_or_reuse_plan`` 幂等逻辑。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from datetime import date, datetime, time, timedelta
from typing import Any

from ....common.beijing_time import now_cst, to_cst
from ....common.instrument_registry import known_symbols
from ....common.trading_calendar import TradingCalendarError, previous_trading_day, trading_day_of
from ...infrastructure.ctp.subscription_manager import live_main_contract
from ...infrastructure.market_data.contract_chain import MainContractMap, load_contract_map
from ...infrastructure.trading_sessions import static_sessions
from .detector import ValidatedRollEvent, contract_is_valid
from .executor_types import _next_exec_bar
from .service import MODE_PREOPEN, run_detection

PREOPEN_LOOKAHEAD = timedelta(minutes=35)
PREOPEN_GRACE = timedelta(minutes=5)
CFFEX_SYMBOLS = frozenset({"IF", "IH", "IC", "IM", "T", "TF", "TS", "TL"})
# 盘前窗口只在这些本地小时运行（夜盘/日盘首段前，含首段后 grace）。
_PREOPEN_HOURS = frozenset({8, 9, 20, 21})


def _first_session_bar(symbol: str, day: date) -> datetime:
    """目标交易日第一根可交易 bar 的定位（与事实表 ts 构造口径一致）。

    夜盘只在“前一交易日与目标交易日为相邻交易日（gap=1）或隔周末（gap=3）”
    时存在；长假后首个交易日（gap=2/4+）没有前夜夜盘，首段是日盘 09:00/09:30。
    旧实现一律取 previous_trading_day 21:00，会把长假后首日误判为无首段而漏检。
    """
    code = "".join(ch for ch in symbol if not ch.isdigit()).upper()
    sessions = list(static_sessions(symbol) or [])
    previous = previous_trading_day(day)
    has_night = any(session.start.hour >= 20 for session in sessions)
    if has_night and (day - previous).days in (1, 3):
        return to_cst(datetime.combine(previous, time(21, 0)))
    if code in CFFEX_SYMBOLS:
        return to_cst(datetime.combine(day, time(9, 30)))
    return to_cst(datetime.combine(day, time(9, 0)))


def _make_event(
    symbol: str,
    target_day: date,
    event_ts: datetime,
    contract_map: MainContractMap,
    resolve: Callable[[str], str | None],
) -> ValidatedRollEvent | None:
    try:
        old_contract = contract_map.contract_for(symbol, previous_trading_day(target_day))
    except (TradingCalendarError, ValueError, KeyError):
        return None
    if not old_contract:
        return None
    # 若主映射已显式覆盖目标交易日（盘前刷新/历史回放），以映射为准；
    # 否则用 TQ 实时快照（只取快照，不回落配置/规则）。
    if contract_map.has_mapping(symbol, target_day):
        new_contract = str(contract_map.contract_for(symbol, target_day) or "").strip()
    else:
        new_contract = str(resolve(symbol) or "").strip()
    if not new_contract or new_contract.upper() == old_contract.upper():
        return None
    if not contract_is_valid(symbol, old_contract) or not contract_is_valid(symbol, new_contract):
        return None
    return ValidatedRollEvent(
        symbol=symbol,
        old_contract=old_contract,
        new_contract=new_contract,
        event_ts=event_ts,
        verified=True,
        validation="ok_live_main_contract",
    )


def build_preopen_events(
    now: datetime | None = None,
    *,
    mapping: MainContractMap | None = None,
    resolve: Callable[[str], str | None] = live_main_contract,
    symbols: Sequence[str] | None = None,
) -> list[ValidatedRollEvent]:
    """用实时主力快照生成首段前/首段 grace 内的换月事件（不落库、不建计划）。"""
    moment = to_cst(now or now_cst())
    contract_map = mapping or load_contract_map()
    targets = list(symbols) if symbols is not None else list(known_symbols())
    events: list[ValidatedRollEvent] = []
    for symbol in targets:
        if not contract_map.has_symbol(symbol):
            continue
        event: ValidatedRollEvent | None = None
        try:
            next_bar = to_cst(_next_exec_bar(symbol, moment, include_current=False))
        except (TradingCalendarError, ValueError, KeyError):
            next_bar = None
        if next_bar is not None:
            remaining = next_bar - moment
            if timedelta(0) < remaining <= PREOPEN_LOOKAHEAD:
                try:
                    target_day = trading_day_of(next_bar)
                    if _first_session_bar(symbol, target_day) == next_bar:
                        event = _make_event(symbol, target_day, next_bar, contract_map, resolve)
                except (TradingCalendarError, ValueError, KeyError):
                    event = None
        if event is None:
            # 首段 grace：TQ 快照/CTP 快照在开盘瞬间才就绪时，仍在本首段窗口内补建计划。
            try:
                grace_day = trading_day_of(moment)
                first_bar = _first_session_bar(symbol, grace_day)
                if first_bar <= moment <= first_bar + PREOPEN_GRACE:
                    event = _make_event(symbol, grace_day, first_bar, contract_map, resolve)
            except (TradingCalendarError, ValueError, KeyError):
                event = None
        if event is not None:
            events.append(event)
    return events


async def run_preopen_detection(
    now: datetime | None = None,
    *,
    mapping: MainContractMap | None = None,
    resolve: Callable[[str], str | None] = live_main_contract,
    symbols: Sequence[str] | None = None,
    detection_runner: Callable[..., Awaitable[dict[str, Any]]] = run_detection,
) -> dict[str, Any]:
    """首段前/gap 内检测并建计划；无候选或不在窗口返回空摘要。"""
    moment = to_cst(now or now_cst())
    summary: dict[str, Any] = {
        "events": 0,
        "days": [],
        "planned": 0,
        "reused": 0,
        "manual": 0,
        "failed": 0,
        "observations": 0,
        "errors": 0,
    }
    if moment.hour not in _PREOPEN_HOURS:
        return summary
    events = build_preopen_events(moment, mapping=mapping, resolve=resolve, symbols=symbols)
    if not events:
        return summary
    by_day: dict[date, list[ValidatedRollEvent]] = {}
    for event in events:
        by_day.setdefault(trading_day_of(event.event_ts), []).append(event)
    summary["events"] = len(events)
    for day in sorted(by_day):
        day_events = by_day[day]
        result = await detection_runner(day, mode=MODE_PREOPEN, events=day_events)
        summary["days"].append(day.isoformat())
        for key in ("planned", "reused", "manual", "failed", "observations", "errors"):
            summary[key] += int(result.get(key, 0) or 0)
    return summary


__all__ = ["PREOPEN_GRACE", "PREOPEN_LOOKAHEAD", "build_preopen_events", "run_preopen_detection"]
