"""Batch B 滚动回测合成夹具：真实交易日历 + 合成日线/15m bars + IR/CODE 样例。

窗口 2025-12-08..2025-12-19（真实日历覆盖，无节假日）：
- 日线窗口 N=1，门槛 100 万元；日线 close=1000：
  rb 乘数 10、hc 10、cu 5、al 5；volume 200 高 / 10 低；
  cu 高量 200 恰好 1000*200*5=1,000,000 元 == 门槛（合法边界）。
- 生效名单（as_of=前一交易日）：
  Dec8 rb,hc；Dec9 rb,hc；Dec10 rb,hc；Dec11 rb,hc,cu,al；Dec12 rb,hc,cu,al；
  Dec15 rb,cu,al（hc 移出→exit_only）；Dec16 rb,cu,al；
  Dec17 全局失败日（as_of Dec16 日线缺失→evaluated_count=0）degraded 保留 rb,cu,al 且 blocked；
  Dec18 合法零成员（全部低量，evaluated_count=3>0）；
  Dec19 rb 重新纳入，cu/al/hc 仍在 exit_only。
- 15m bars：每交易日 09:00..14:45（hc 在 Dec12 跳过 14:45 以让 14:30 信号之后的下一条为
  Dec12 21:00 夜盘，归 Dec15）；每交易日 T 另有前一交易日 21:00/21:15 夜盘两根。
  cu 自 trading_day>=Dec18 起 close=300（触发 LONG->FLAT CLOSE）；
  zn 仅在 Dec12 14:45 close=777（移出前 s2 OPEN intent 于 Dec15 首根前取消 exit-only）；
  al 仅在 Dec16 14:45 close=777（全局失败日前 s3 OPEN intent 于 Dec17 首根前取消 blocked）；
  hc/rb 恒 1000（hc 由 s1 持有到末）。
"""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from futures_trading.common.market_data_dto import Bar
from futures_trading.common.trading_calendar import next_trading_day, previous_trading_day, trading_day_of
from futures_trading.common.types import Price, Quantity
from futures_trading.trading.application.strategy.backtest.backtest_service import BacktestJobSpec
from futures_trading.trading.application.strategy.backtest.rolling_plan import (
    RollingTimeline,
    build_rolling_timeline,
)
from futures_trading.trading.application.strategy.universe import build_catalog_snapshot, resolve_universe
from futures_trading.trading.domain.strategy_ir.validator import validate_ir
from futures_trading.trading.domain.strategy_plan.validator import validate_plan
from futures_trading.trading.domain.universe import normalize_auto_universe

START = date(2025, 12, 8)
END = date(2025, 12, 19)
DEC16 = date(2025, 12, 16)

POLICY_RAW: dict[str, Any] = {
    "mode": "auto_turnover",
    "eligibility_groups": ["RETAIL"],
    "window_trading_days": 1,
    "min_avg_turnover_yuan": 1_000_000,
}
POLICY = normalize_auto_universe(POLICY_RAW)

TRADING_DAYS: tuple[date, ...] = (
    date(2025, 12, 8),
    date(2025, 12, 9),
    date(2025, 12, 10),
    date(2025, 12, 11),
    date(2025, 12, 12),
    date(2025, 12, 15),
    date(2025, 12, 16),
    date(2025, 12, 17),
    date(2025, 12, 18),
    date(2025, 12, 19),
)
SYNTH_SYMBOLS: tuple[str, ...] = ("rb", "hc", "zn", "cu", "al")
ACTIVE_BY_DAY: dict[date, frozenset[str]] = {
    date(2025, 12, 8): frozenset({"rb", "hc", "zn"}),
    date(2025, 12, 9): frozenset({"rb", "hc", "zn"}),
    date(2025, 12, 10): frozenset({"rb", "hc", "zn"}),
    date(2025, 12, 11): frozenset({"rb", "hc", "zn", "cu", "al"}),
    date(2025, 12, 12): frozenset({"rb", "hc", "zn", "cu", "al"}),
    date(2025, 12, 15): frozenset({"rb", "cu", "al"}),
    date(2025, 12, 16): frozenset({"rb", "cu", "al"}),
    date(2025, 12, 17): frozenset({"rb", "cu", "al"}),
    date(2025, 12, 18): frozenset(),
    date(2025, 12, 19): frozenset({"rb"}),
}
AS_OF_BY_DAY: dict[date, date] = {day: previous_trading_day(day) for day in TRADING_DAYS}


def _day_bars_table() -> dict[date, dict[str, tuple[Decimal, Decimal]]]:
    """as_of 日 → {symbol: (close, volume)}；Dec16 全缺（触发全局失败日）。"""
    table: dict[date, dict[str, tuple[Decimal, Decimal]]] = {}
    for _day, as_of in AS_OF_BY_DAY.items():
        if as_of == DEC16:
            continue
        target = next_trading_day(as_of)
        active = ACTIVE_BY_DAY[target]
        table[as_of] = {
            symbol: (Decimal("1000"), Decimal("200") if symbol in active else Decimal("10")) for symbol in SYNTH_SYMBOLS
        }
    return table


DAY_BARS: dict[date, dict[str, tuple[Decimal, Decimal]]] = _day_bars_table()


def day_bars_loader(symbol: str, interval: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
    """共享 resolver 的注入 loader：只返回 [start,end) 内的合成日线记录。"""
    if interval != "day":
        return []
    rows: list[dict[str, Any]] = []
    for day, by_symbol in DAY_BARS.items():
        ts = datetime.combine(day, time.min)
        if not (start <= ts < end) or symbol not in by_symbol:
            continue
        close, volume = by_symbol[symbol]
        rows.append({"ts": ts, "close": close, "volume": volume})
    return rows


def synthetic_timeline(tmp_path: Any) -> tuple[RollingTimeline, Any]:
    """用真实 strict resolver + 合成日线构建时间轴；返回 (timeline, catalog)。"""
    catalog = build_catalog_snapshot()
    timeline = build_rolling_timeline(
        POLICY,
        START,
        END,
        resolve=resolve_universe,
        data_root=tmp_path,
        catalog=catalog,
        bars_loader=day_bars_loader,
    )
    return timeline, catalog


# ------------------------------------------------------------------ 15m bars


def _close_for(symbol: str, ts: datetime) -> Decimal:
    day = trading_day_of(ts)
    if symbol == "cu" and day >= date(2025, 12, 18):
        return Decimal("300")
    if symbol == "zn" and ts == datetime(2025, 12, 12, 14, 45):
        # 移出前最后一根 zn 信号 bar：s2 在 Dec15 首根前应被取消（UNIVERSE_EXIT_ONLY）
        return Decimal("777")
    if symbol == "al" and ts == datetime(2025, 12, 16, 14, 45):
        # 全局失败日前最后一根 al 信号 bar：s3 在 Dec17 首根前应被取消（UNIVERSE_ENTRY_BLOCKED）
        return Decimal("777")
    return Decimal("1000")


def _rolling_bar(symbol: str, ts: datetime, *, interval_minutes: int = 15) -> Bar:
    close = _close_for(symbol, ts)
    return Bar(
        symbol=symbol,
        interval_minutes=interval_minutes,
        ts=ts,
        open=Price(close),
        high=Price(close + Decimal("5")),
        low=Price(close - Decimal("5")),
        close=Price(close),
        volume=Quantity(Decimal("1000")),
        contract="",
    )


def synthetic_15m_bars() -> dict[str, list[Bar]]:
    """合成 15m bars（按 ts 升序；含夜盘归属与 warmup 所需 Dec5 日盘）。"""
    bars: dict[str, list[Bar]] = {symbol: [] for symbol in SYNTH_SYMBOLS}
    session_days = [date(2025, 12, 5), *TRADING_DAYS]
    for symbol in SYNTH_SYMBOLS:
        rows: list[Bar] = []
        for day in session_days:
            for minute in range(9 * 60, 15 * 60, 15):
                if day == date(2025, 12, 12) and minute == 14 * 60 + 45 and symbol == "hc":
                    # hc Dec12 最后一根 15m 为 14:30（close 14:45 可交易）；下一条为夜盘→Dec15
                    # （仅 hc 留此 gap：供 CODE 市价开仓单跨生效日被撤测试；zn 保留 14:45）
                    continue
                ts = datetime.combine(day, time(minute // 60, minute % 60))
                rows.append(_rolling_bar(symbol, ts))
        for day in TRADING_DAYS:
            prev = previous_trading_day(day)
            for hour, minute in ((21, 0), (21, 15)):
                rows.append(_rolling_bar(symbol, datetime.combine(prev, time(hour, minute))))
        rows.sort(key=lambda item: item.ts)
        bars[symbol] = rows
    return bars


class MinuteFeeder:
    """内存 15m loader：记录被读取的 symbol/区间（用于验证未激活候选不加载）。"""

    def __init__(self, bars: dict[str, list[Bar]] | None = None) -> None:
        self.bars = bars if bars is not None else synthetic_15m_bars()
        self.calls: list[tuple[str, str, datetime, datetime]] = []
        self.symbols_loaded: set[str] = set()

    def __call__(self, symbol: str, interval: str, start: datetime, end: datetime) -> list[Bar]:
        self.calls.append((symbol, interval, start, end))
        self.symbols_loaded.add(symbol)
        if interval != "15m":
            return []
        return [bar for bar in self.bars.get(symbol, []) if start <= bar.ts < end]


# ------------------------------------------------------------------ CODE 策略


CODE_MEMBERSHIP = '''
from futures_trading.strategy_sdk import Strategy, Bar, CodeContext

class RollingMembershipCode(Strategy):
    """正确使用新 SDK：只交易 active，exit-only 只平仓。"""
    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:
        sym = bar.symbol
        m = ctx.membership()
        inst = ctx.instrument(sym)
        if inst is None or (sym not in m.active and sym not in m.exit_only):
            return
        if sym in m.exit_only:
            if ctx.position(sym) is not None:
                ctx.close(sym, reason="exit-only:" + sym)
            return
        if sym in m.active and ctx.position(sym) is None:
            ctx.open(sym, "LONG", lots=1, reason="active:" + sym)
'''

CODE_HARDCODED_RB = '''
from futures_trading.strategy_sdk import Strategy, Bar, CodeContext

class RollingHardcodedCode(Strategy):
    """旧式硬编码 INSTRUMENTS：每根 bar 都尝试开多 rb（不看 membership）。
    自动跟踪下仍只会交易 rb（新成员 cu/zn/al 不被它交易），且 rb 移出后父进程
    门禁在 signal→intent 处拒绝其 OPEN（REJECTED/UNIVERSE_EXIT_ONLY）。"""
    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:
        if bar.symbol != "rb":
            return
        ctx.open("rb", "LONG", lots=1, reason="hardcoded-rb")
'''

CODE_OPEN_NO_CLOSE = '''
from futures_trading.strategy_sdk import Strategy, Bar, CodeContext

class RollingOpenHoldCode(Strategy):
    """无视 membership 的旧式策略：每根 bar 都尝试开多，从不平仓。
    active 且已持多仓时由管线按同向净敞口忽略（IGNORED）；移出后（exit-only）父进程
    门禁在信号→intent 处直接拒绝（REJECTED/UNIVERSE_EXIT_ONLY），不得加仓/重开。"""
    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:
        ctx.open(bar.symbol, "LONG", lots=1, reason="open-and-hold")
'''

CODE_WARMUP_DEPENDENT = '''
from futures_trading.strategy_sdk import Strategy, Bar, CodeContext

class RollingWarmupCode(Strategy):
    """需要 2 根 warmup + 当根共 3 根历史才开仓：验证 warmup 已预热且本身不产生 on_bar 决策。"""
    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:
        if ctx.position(bar.symbol) is None and len(ctx.bars(bar.symbol, "15m", 10)) >= 3:
            ctx.open(bar.symbol, "LONG", lots=1, reason="warmup-ready")
'''

CODE_OPEN_LIMIT = '''
from futures_trading.strategy_sdk import Strategy, Bar, CodeContext

class RollingRestingLimitCode(Strategy):
    """hc 上一笔远离市价的 resting LIMIT 入场，移出生效后应被撤销。"""
    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:
        if bar.symbol == "hc" and ctx.position("hc") is None and not ctx.state().get("sent"):
            ctx.save_state({**ctx.state(), "sent": True})
            ctx.open_limit("hc", "LONG", price=1, ttl_bars=1000, lots=1, client_order_id="hc-limit-1", reason="rest")
'''

CODE_LAST_BAR_PENDING_OPEN = '''
from datetime import datetime
from futures_trading.strategy_sdk import Strategy, Bar, CodeContext

class RollingLastBarPendingCode(Strategy):
    """hc Dec12 14:30 信号提交市价开仓单；下一执行 bar 是 Dec15 首根（夜盘）。
    生效日 T 首根前应撤单，绝不成交（迟到的 broker 挂单不得开仓）。"""
    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:
        if (
            bar.symbol == "hc"
            and bar.ts == datetime(2025, 12, 12, 14, 30)
            and ctx.position("hc") is None
            and not ctx.state().get("sent")
        ):
            ctx.save_state({**ctx.state(), "sent": True})
            ctx.open("hc", "LONG", lots=1, reason="last-bar-open")
'''


# ------------------------------------------------------------------ IR plan/ir


def _rolling_cmp(op: str, value: object) -> dict[str, Any]:
    return {
        "op": "CMP",
        "left": {"kind": "BAR_FIELD", "field": "close", "tf": "15m"},
        "cmp": op,
        "right": {"kind": "CONST", "value": str(value)},
    }


def ir_plan() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "source": "form_generated",
        "universe": dict(POLICY),
        "timeframes": {"execution": "15m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "s1",
                "name": "状态机开平",
                "summary": "close>500 开多并持有；close<400 平仓；移出后仅平仓",
                "execution": {"timeframe": "15m", "mode": "next_open"},
            },
            {
                "id": "s2",
                "name": "移出前迟到开仓",
                "summary": "zn close<=800 时开仓（移出生效前 intent 应在首根前取消）",
                "execution": {"timeframe": "15m", "mode": "next_open"},
            },
            {
                "id": "s3",
                "name": "全局失败前迟到开仓",
                "summary": "al close==777 时开仓（全局失败日首根前 intent 应被取消）",
                "execution": {"timeframe": "15m", "mode": "next_open"},
            },
        ],
    }


def ir_payload() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "universe": dict(POLICY),
        "timeframes": {"execution": "15m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "s1",
                "symbols": ["rb", "hc", "cu"],
                "timeframes": ["15m"],
                "evaluate_on": ["15m"],
                "conditions": _rolling_cmp("GT", 500),
                "actions": [{"type": "OPEN", "direction": "LONG", "lots": 1}],
                "execution": {"mode": "next_open"},
                "state_machine": {
                    "initial": "FLAT",
                    "states": {
                        "FLAT": {
                            "on": [
                                {
                                    "to": "LONG",
                                    "when": _rolling_cmp("GT", 500),
                                    "actions": [{"type": "OPEN", "direction": "LONG", "lots": 1}],
                                }
                            ]
                        },
                        "LONG": {
                            "on": [
                                {
                                    "to": "FLAT",
                                    "when": _rolling_cmp("LT", 400),
                                    "actions": [{"type": "CLOSE", "scope": "rule"}],
                                },
                                {
                                    "to": "LONG",
                                    "when": _rolling_cmp("GT", 500),
                                    "actions": [{"type": "OPEN", "direction": "LONG", "lots": 1}],
                                },
                            ]
                        },
                    },
                },
                "cooldown": {"after_open_bars": 0, "after_close_bars": 0, "scope": "entry"},
                "params": {},
            },
            {
                "id": "s2",
                "symbols": ["zn"],
                "timeframes": ["15m"],
                "evaluate_on": ["15m"],
                "conditions": _rolling_cmp("LTE", 800),
                "actions": [{"type": "OPEN", "direction": "LONG", "lots": 1}],
                "execution": {"mode": "next_open"},
                "cooldown": {"after_open_bars": 0, "after_close_bars": 0, "scope": "entry"},
                "params": {},
            },
            {
                "id": "s3",
                "symbols": ["al"],
                "timeframes": ["15m"],
                "evaluate_on": ["15m"],
                "conditions": _rolling_cmp("EQ", 777),
                "actions": [{"type": "OPEN", "direction": "LONG", "lots": 1}],
                "execution": {"mode": "next_open"},
                "cooldown": {"after_open_bars": 0, "after_close_bars": 0, "scope": "entry"},
                "params": {},
            },
        ],
        "position_policy": {
            "ownership": "open_rule",
            "reverse": False,
            "stack": False,
            "adopt_external": False,
            "max_open_per_symbol": 1,
        },
    }


# ------------------------------------------------------------------ specs


def make_code_spec(
    code: str,
    *,
    warmup_bars: int = 0,
    policy: dict[str, Any] | None = None,
    start_date: date = START,
    end_date: date = END,
    signal_intervals: tuple[str, ...] = ("15m",),
    execution_interval: str = "15m",
    strategy_name: str = "rolling-code",
) -> BacktestJobSpec:
    raw: dict[str, Any] = {
        "symbols": [],
        "interval": "15m",
        "params": {},
        "strategy_kind": "CODE",
        "strategy_code": code,
        "plan": None,
        "ir": None,
        "plan_hash": None,
        "compiled_hash": None,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "universe_policy": dict(policy or POLICY),
        "signal_intervals": list(signal_intervals),
        "execution_interval": execution_interval,
        "warmup_bars": warmup_bars,
        "strategy_name": strategy_name,
    }
    spec = BacktestJobSpec.from_dict(raw)
    spec.validate()
    return spec


def make_ir_spec(
    *,
    warmup_bars: int = 0,
    plan: dict[str, Any] | None = None,
    ir: dict[str, Any] | None = None,
    start_date: date = START,
    end_date: date = END,
    strategy_name: str = "rolling-ir",
) -> BacktestJobSpec:
    raw_plan = plan if plan is not None else ir_plan()
    raw_ir = ir if ir is not None else ir_payload()
    plan_result = validate_plan(raw_plan, mode="ir")
    ir_result = validate_ir(raw_ir, plan=plan_result.normalized_plan)
    normalized_plan = plan_result.normalized_plan
    timeframes = normalized_plan["timeframes"]
    raw: dict[str, Any] = {
        "symbols": [],
        "interval": str(timeframes["evaluation"][0]),
        "params": {},
        "strategy_kind": "IR",
        "strategy_code": None,
        "plan": normalized_plan,
        "ir": ir_result.normalized_ir,
        "plan_hash": plan_result.plan_hash,
        "compiled_hash": ir_result.compiled_hash,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "universe_policy": dict(POLICY),
        "signal_intervals": [str(tf) for tf in timeframes["evaluation"]],
        "execution_interval": str(timeframes["execution"]),
        "warmup_bars": warmup_bars,
        "strategy_name": strategy_name,
    }
    spec = BacktestJobSpec.from_dict(raw)
    spec.validate()
    return spec


__all__ = [
    "ACTIVE_BY_DAY",
    "AS_OF_BY_DAY",
    "CODE_HARDCODED_RB",
    "CODE_LAST_BAR_PENDING_OPEN",
    "CODE_MEMBERSHIP",
    "CODE_OPEN_LIMIT",
    "CODE_OPEN_NO_CLOSE",
    "CODE_WARMUP_DEPENDENT",
    "DAY_BARS",
    "END",
    "MinuteFeeder",
    "POLICY",
    "POLICY_RAW",
    "START",
    "SYNTH_SYMBOLS",
    "TRADING_DAYS",
    "day_bars_loader",
    "ir_payload",
    "ir_plan",
    "make_code_spec",
    "make_ir_spec",
    "synthetic_15m_bars",
    "synthetic_timeline",
]
