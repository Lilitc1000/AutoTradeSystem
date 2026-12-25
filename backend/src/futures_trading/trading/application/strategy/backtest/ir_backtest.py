"""IR v1 回测引擎：全局事件时钟 + 报告/时间线摘要。

与旧 ``MultiPeriodBacktestEngine`` 的关键差异：

- 事件按 ``(close_ts, phase_rank, timeframe_minutes, symbol, rule_id)``
  统一排序；同一时刻执行 bar 的成交先于信号评估（INV-RT-04）；
- 每个 ``(symbol, rule)`` 使用独立状态；条件/指标 as-of 最近闭合 bar；
- 信号只创建 PENDING intent，下一根执行 bar 的开盘事件才成交；
- 报告记录规则/周期/执行模式/TTL=无/执行价格来源/取消原因/lookahead；
- 状态事件由 runtime 产生，报告携带 ``timeline`` 供 Parquet/DB 落盘。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import cast

from .....common.market_data_dto import Bar
from ....domain.strategy_contract import sha256_hex, timeframe_minutes
from ...roll import RollBook, RollEvent
from ..live.strategy_ir_runtime import IrRuntime
from ..live.strategy_ir_types import PHASE_EXECUTION, PHASE_SIGNAL, IrEvent
from .engine import BacktestCancelled
from .metrics import compute_instance_metrics
from .report_meta import build_roll_meta
from .runner import BacktestReport, _json_safe

# 无换月的 IR 回测中，闭合 bar 登记复用 phase 0，确保任何周期在同时刻的
# 执行/信号事件之前已进入 as-of 缓存（缺失会退化为显式 DATA_GAP）。
PHASE_BAR_CLOSE = 0

IR_ENGINE_VERSION = "strategy-ir-v1"
EXECUTION_PRICE_SOURCE = "bar_open"
# 回测中 intent 只活到下一根执行 bar 开盘，不设等待根数/秒数（INV-EX-02）。
EXECUTION_TTL = "none"


@dataclass(frozen=True)
class IrBacktestConfig:
    """一次 IR 回测的不可变元信息（报告复现用）。"""

    run_id: str
    plan: dict[str, object]
    ir: dict[str, object]
    strategy_name: str = ""
    initial_capital: Decimal = Decimal("1000000")
    risk_per_trade_pct: Decimal = Decimal("0.01")
    lookahead_check: bool = True
    # 换月默认 auto（与实盘共用 RollPolicy）；显式传 none 可关闭注入。
    roll_mode: str = "auto"
    # B-5：IR 指标目前直接吃主连真实价（无后复权序列），实际口径固定
    # ``none``；``roll_adjust_requested`` 保留请求值，报告显式标记不支持，
    # 不得静默把请求的 ratio/difference 当成已生效。
    roll_adjust: str = "none"
    roll_adjust_requested: str = "ratio"
    # auto_turnover：IR universe 无静态 symbols；报告 universe 展示候选并集（仅审计）。
    # static 保持 None，报告 universe 仍从 IR universe.symbols 读取（逐位不变）。
    runtime_symbols: tuple[str, ...] | None = None


@dataclass
class IrBacktestResult:
    """IR 回测产出。"""

    equity_curve: list[tuple[datetime, Decimal]] = field(default_factory=list)
    trades: list[dict[str, object]] = field(default_factory=list)
    events: list[IrEvent] = field(default_factory=list)
    final_equity: Decimal = Decimal("0")
    bars_processed: int = 0
    lookahead_checks: int = 0
    lookahead_violations: list[dict[str, object]] = field(default_factory=list)
    intent_cancelled_reason: dict[str, int] = field(default_factory=dict)
    execution_checks: int = 0
    protection_stats: dict[str, int] = field(default_factory=dict)
    roll_events: list[dict[str, object]] = field(default_factory=list)
    # R-11.12：报告换月 meta 的输入事实。engine 填充；直接构造 result 的旧
    # 调用方保留 None/0，由 build_roll_meta 的退路推导，不伪造“不适用”。
    roll_event_count: int = 0
    roll_source_present: bool = True
    roll_has_symbols: bool | None = None
    # A2：成本快照（profile 版本/手续费/滑点/保证金峰值/拒绝次数），与经典回测同构。
    cost: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class _Event:
    """内部事件：只用于排序，不写入时间线。"""

    close_ts: datetime
    phase_rank: int
    timeframe_minutes: int
    symbol: str
    rule_id: str
    kind: str
    bar: Bar


class IrBacktestEngine:
    """事件驱动的 IR 回测主循环。"""

    def __init__(
        self,
        runtime: IrRuntime,
        bars: Mapping[tuple[str, str], Sequence[Bar]],
        *,
        roll_book: RollBook | None = None,
        roll_mode: str = "auto",
    ) -> None:
        self.runtime = runtime
        self.bars = bars
        self.ir = runtime.ir
        self.roll_book = roll_book
        self.roll_mode = roll_mode
        self._roll_symbols = {str(symbol) for (symbol, _tf) in bars}
        self._roll_events: list[RollEvent] = []
        if roll_mode not in {"auto", "none"}:
            raise ValueError("roll_mode 必须是 auto/none")
        if roll_mode == "auto" and roll_book is not None:
            # B-2：事件文件 key 与回测实际 symbol（普通小写、CZCE 大写）不一致时，
            # 由 events_for 统一把 event.symbol 绑定到查询 symbol，保证与 IR
            # runtime 的 pending/ownership 身份键同形。
            self._roll_events = sorted(
                (event for symbol in self._roll_symbols for event in roll_book.events_for(symbol)),
                key=lambda item: item.ts,
            )

    def build_events(self) -> list[_Event]:
        """合并执行 bar 与各规则信号 bar 为统一事件轴。"""
        timeframes = self.ir["timeframes"]
        assert isinstance(timeframes, dict)
        execution_tf = str(timeframes.get("execution") or "")
        rules = self.ir["rules"]
        assert isinstance(rules, list)
        universe = self.ir["universe"]
        assert isinstance(universe, dict)
        universe_symbols = [str(symbol) for symbol in universe["symbols"]]

        events: list[_Event] = []
        execution_minutes = timeframe_minutes(execution_tf)
        for (symbol, tf), bars in self.bars.items():
            minutes = timeframe_minutes(tf)
            for bar in bars:
                close_ts = bar.ts + _minutes(bar)
                # 所有周期都先登记闭合 bar：条件可以引用非 evaluate_on 周期
                # （如 3m 规则读 15m），登记必须早于同时刻的执行/信号事件。
                events.append(
                    _Event(
                        close_ts=close_ts,
                        phase_rank=PHASE_BAR_CLOSE,
                        timeframe_minutes=minutes,
                        symbol=symbol,
                        rule_id="",
                        kind="bar",
                        bar=bar,
                    )
                )
                if tf == execution_tf:
                    events.append(
                        _Event(
                            close_ts=close_ts,
                            phase_rank=PHASE_EXECUTION,
                            timeframe_minutes=execution_minutes,
                            symbol=symbol,
                            rule_id="",
                            kind="execution",
                            bar=bar,
                        )
                    )

        for rule in rules:
            if not isinstance(rule, dict) or not bool(rule.get("enabled", True)):
                continue
            rule_id = str(rule["id"])
            evaluate_on = rule.get("evaluate_on")
            if not isinstance(evaluate_on, list):
                continue
            rule_symbols_value = rule.get("symbols")
            rule_symbols = (
                [str(item) for item in rule_symbols_value] if isinstance(rule_symbols_value, list) else universe_symbols
            )
            for tf in [str(item) for item in evaluate_on]:
                minutes = timeframe_minutes(tf)
                for symbol in rule_symbols:
                    for bar in self.bars.get((symbol, tf), ()):
                        events.append(
                            _Event(
                                close_ts=bar.ts + _minutes(bar),
                                phase_rank=PHASE_SIGNAL,
                                timeframe_minutes=minutes,
                                symbol=symbol,
                                rule_id=rule_id,
                                kind="signal",
                                bar=bar,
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

    def run(
        self,
        *,
        progress_callback: Callable[[int], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> IrBacktestResult:
        result = IrBacktestResult()
        events = self.build_events()
        if not events:
            return result
        total = max(len(events), 1)
        last_pct = 0
        next_cancel = max(total // 100, 100)
        current_ts: datetime | None = None
        roll_index = 0

        for processed, event in enumerate(events, start=1):
            # 事件 ts 可能落在两根 bar 之间：在本次事件时刻前把到期换月注入
            # runtime，由事件后第一根执行 bar 的 open 成交（INV-ROLL-22）。
            while roll_index < len(self._roll_events) and _comparable_ts(
                self._roll_events[roll_index].ts
            ) <= _comparable_ts(event.close_ts):
                self.runtime.queue_roll_event(self._roll_events[roll_index])
                roll_index += 1
            if current_ts is not None and event.close_ts != current_ts:
                self.runtime.record_equity(current_ts)
            current_ts = event.close_ts
            self.runtime.advance_to(event.close_ts)
            accepted = self.runtime.register_bar(event.bar)
            # F-82：register_bar 拒绝的 provisional/partial/非 final bar 不得再
            # 驱动执行或信号（实盘运行时同样 fail-closed）。重复/迟到但仍是
            # final 的 bar 保持既有语义，交给 on_* 去重。
            if accepted or not _is_non_final_bar(event.bar):
                if event.kind == "execution":
                    # 执行 bar 只撮合一次；重复投递（同一 final）不会二次成交。
                    self.runtime.on_execution_bar(event.bar)
                elif event.kind == "signal":
                    self.runtime.on_signal_bar(event.bar, event.rule_id)
            result.bars_processed += 1
            if progress_callback is not None:
                pct = min(100, processed * 100 // total)
                if pct > last_pct:
                    last_pct = pct
                    progress_callback(pct)
            if cancel_check is not None and processed >= next_cancel:
                if cancel_check():
                    raise BacktestCancelled(f"回测已被取消（已处理 {processed}/{total} 个事件）")
                next_cancel = processed + max(total // 100, 100)

        if current_ts is not None:
            self.runtime.record_equity(current_ts)
        self.runtime.finalize()
        if progress_callback is not None and last_pct < 100:
            progress_callback(100)

        result.equity_curve = self.runtime.equity_curve
        result.trades = self.runtime.trades
        result.events = self.runtime.events
        result.final_equity = self.runtime.equity()
        result.lookahead_checks = self.runtime.lookahead_checks
        result.lookahead_violations = self.runtime.lookahead_violations
        result.intent_cancelled_reason = self.runtime.cancelled_reasons
        result.execution_checks = self.runtime.execution_checks
        result.protection_stats = self.runtime.protection_stats
        result.roll_events = self.runtime.roll_events
        # R-11.12：报告换月三态的事实来源（事件数=区间输入事件，非执行行数）。
        result.roll_event_count = len(self._roll_events)
        result.roll_source_present = self.roll_book.source_present if self.roll_book is not None else True
        result.roll_has_symbols = (
            any(self.roll_book.has_symbol(symbol) for symbol in self._roll_symbols)
            if self.roll_book is not None
            else False
        )
        roll_cost = sum(
            (
                Decimal(str(event.get("cost")))
                for event in result.roll_events
                if str(event.get("cost", "")) not in ("", "NOT_APPLICABLE")
            ),
            Decimal("0"),
        )
        result.cost = self.runtime.cost_report(roll_cost=roll_cost)
        return result


def build_ir_report(
    *,
    config: IrBacktestConfig,
    result: IrBacktestResult,
) -> BacktestReport:
    """IR 回测报告：规则/周期/执行/TTL=无/价格来源/lookahead/时间线摘要。"""
    plan = config.plan
    ir = config.ir
    metrics = compute_instance_metrics(
        result.equity_curve,
        result.trades,
        config.initial_capital,
        risk_budget_per_trade=config.initial_capital * config.risk_per_trade_pct,
    )
    timeframes = ir["timeframes"]
    assert isinstance(timeframes, dict)
    evaluation = [str(tf) for tf in timeframes.get("evaluation", [])]
    execution = str(timeframes.get("execution") or "")
    roll_executed_count = sum(1 for row in result.roll_events if str(row.get("status")) == "EXECUTED")
    roll_meta = build_roll_meta(
        source_present=result.roll_source_present,
        has_symbols=result.roll_has_symbols,
        event_count=max(result.roll_event_count, len(result.roll_events)),
        executed_count=roll_executed_count,
        roll_mode=config.roll_mode,
    )
    rules = _report_rules(ir, plan)
    timeline = [event.to_dict() for event in result.events]
    counts = Counter(str(event.event_type) for event in result.events)
    intent_counts = Counter(
        str(event.intent_status)
        for event in result.events
        if event.intent_status is not None
        and (event.event_type == "ACTION_INTENT_CREATED" or event.event_type.startswith("INTENT_"))
    )
    lookahead_status = "PASS" if not result.lookahead_violations else "FAIL"
    first_ts = result.events[0].ts if result.events else None
    last_ts = result.events[-1].ts if result.events else None
    # INV-IR-09：报告固化参数快照（顶层 params、schema、规则覆盖），
    # 回测/运行时只读保存后的 ir.params，避免与 version.params 漂移。
    ir_params = ir.get("params")
    ir_params_schema = ir.get("params_schema")
    ir_rules = ir.get("rules")
    params_snapshot = dict(ir_params) if isinstance(ir_params, dict) else {}
    params_schema_snapshot = dict(ir_params_schema) if isinstance(ir_params_schema, dict) else {}
    rule_params_snapshot = {
        str(rule.get("id")): dict(rule.get("params") or {})
        for rule in (ir_rules if isinstance(ir_rules, list) else [])
        if isinstance(rule, dict)
    }
    # IR schema 保证 universe/symbols 存在；沿用 timeframes 的收窄方式，
    # 用 cast 让 mypy 看到 dict/list 结构，不改变运行时取值与缺失时的 KeyError。
    universe = cast("dict[str, object]", ir["universe"])
    raw_universe_symbols = universe.get("symbols")
    universe_symbols: list[str] = (
        [str(symbol) for symbol in raw_universe_symbols]
        if isinstance(raw_universe_symbols, list)
        else [str(symbol) for symbol in (config.runtime_symbols or ())]
    )
    config_payload: dict[str, object] = {
        "strategy_type": "USER",
        "kind": "IR",
        "strategy_name": config.strategy_name,
        "plan_source": str(plan.get("source") or ""),
        "plan_schema_version": plan.get("schema_version"),
        "plan_hash": sha256_hex(plan),
        "ir_schema_version": ir.get("schema_version"),
        "compiled_hash": sha256_hex(ir),
        "engine_version": IR_ENGINE_VERSION,
        "universe": [str(symbol) for symbol in universe_symbols],
        "subscriptions": [{"symbol": str(symbol), "interval": tf} for symbol in universe_symbols for tf in evaluation],
        "signal_intervals": evaluation,
        "execution_interval": execution,
        # R-11.12：IR 周期来自真实 IR 快照；无值才显式不适用。
        "signal_intervals_applicable": bool(evaluation),
        "execution_interval_applicable": bool(execution),
        "timeframes": {"evaluation": evaluation, "execution": execution},
        "rules": rules,
        "params": params_snapshot,
        "params_schema": params_schema_snapshot,
        "rule_params": rule_params_snapshot,
        "execution_mode": "next_open",
        "execution_ttl": EXECUTION_TTL,
        "execution_price_source": EXECUTION_PRICE_SOURCE,
        "execution_check": {
            "status": "PASS",
            "checks": result.execution_checks,
            "price_source": EXECUTION_PRICE_SOURCE,
            "signal_time_lte_fill_time": True,
        },
        "lookahead_check": {
            "status": lookahead_status,
            "checks": result.lookahead_checks,
            "violations": list(result.lookahead_violations),
        },
        "intent_cancelled_reason": dict(result.intent_cancelled_reason),
        "protective_orders": {
            "mode": "bar_high_low",
            "take_profit_basis": "fill_price",
            "registered_stop": int(result.protection_stats.get("registered_stop", 0)),
            "registered_take_profit": int(result.protection_stats.get("registered_take_profit", 0)),
            "triggered_stop": int(result.protection_stats.get("triggered_stop", 0)),
            "triggered_take_profit": int(result.protection_stats.get("triggered_take_profit", 0)),
            "rejected": int(result.protection_stats.get("rejected", 0)),
            "enabled": bool(
                result.protection_stats.get("registered_stop", 0)
                or result.protection_stats.get("registered_take_profit", 0)
            ),
        },
        "timeline_summary": {
            "counts": dict(sorted(counts.items())),
            "intent_counts": dict(sorted(intent_counts.items())),
            "first_ts": first_ts.isoformat() if first_ts else None,
            "last_ts": last_ts.isoformat() if last_ts else None,
            "event_count": len(result.events),
        },
        "roll_mode": config.roll_mode,
        # B-5：IR 尚未接入指标后复权，契约里显式给出「实际口径/请求值/是否
        # 生效」，避免前端把请求的 ratio 误当已应用。
        "roll_adjust": config.roll_adjust,
        "roll_adjust_requested": config.roll_adjust_requested,
        "roll_adjust_applicable": config.roll_adjust_requested == config.roll_adjust,
        "roll_adjust_reason": (
            None if config.roll_adjust_requested == config.roll_adjust else "IR_ROLL_ADJUST_UNSUPPORTED"
        ),
        "roll_count": roll_meta.count,
        "roll_executed_count": roll_meta.executed_count,
        "roll_applicable": roll_meta.applicable,
        "roll_status": roll_meta.status,
        "roll_reason": roll_meta.reason,
        "roll_events": [dict(row) for row in result.roll_events],
        "initial_capital": str(config.initial_capital),
        "risk_per_trade_pct": str(config.risk_per_trade_pct),
        "cost": dict(result.cost),
    }
    return BacktestReport(
        run_id=config.run_id,
        config=config_payload,
        metrics={
            "total_pnl": str(metrics.total_pnl),
            "total_return_pct": str(round(metrics.total_return_pct, 4)),
            "max_drawdown_pct": str(round(metrics.max_drawdown_pct, 4)),
            "sharpe": str(round(metrics.sharpe, 4)),
            "win_rate_pct": str(round(metrics.win_rate_pct, 2)),
            "profit_factor": str(round(metrics.profit_factor, 4)),
            "trade_count": metrics.trade_count,
            "round_trips": metrics.round_trips,
            "avg_win": str(round(metrics.avg_win, 4)),
            "avg_loss": str(round(metrics.avg_loss, 4)),
            "avg_loss_vs_budget_pct": str(round(metrics.avg_loss_vs_budget_pct, 2)),
            "years": str(round(metrics.years, 3)),
        },
        equity_curve=[{"ts": ts.isoformat(), "equity": str(equity)} for ts, equity in result.equity_curve],
        trades=[{key: _json_safe(value) for key, value in trade.items()} for trade in result.trades],
        signal_stats={
            "CONDITION_TRUE": int(counts.get("CONDITION_TRUE", 0)),
            "ACTION_INTENT_CREATED": int(counts.get("ACTION_INTENT_CREATED", 0)),
            "INTENT_EXECUTED": int(counts.get("INTENT_EXECUTED", 0)),
            "INTENT_CANCELLED": int(counts.get("INTENT_CANCELLED", 0)),
            "INTENT_REJECTED": int(counts.get("INTENT_REJECTED", 0)),
            "DATA_GAP": int(counts.get("DATA_GAP", 0)),
        },
        timeline=timeline,
    )


def _report_rules(ir: dict[str, object], plan: dict[str, object]) -> list[dict[str, object]]:
    """规则表：执行语义来自 IR；name/summary 只从 PLAN 快照取展示文案。"""
    plan_rules = plan.get("rules")
    display = {
        str(item.get("id")): item
        for item in (plan_rules if isinstance(plan_rules, list) else [])
        if isinstance(item, dict)
    }
    rules = ir.get("rules")
    output: list[dict[str, object]] = []
    for rule in rules if isinstance(rules, list) else []:
        if not isinstance(rule, dict):
            continue
        rule_id = str(rule.get("id") or "")
        machine = rule.get("state_machine")
        states = machine.get("states") if isinstance(machine, dict) else None
        actions = rule.get("actions")
        output.append(
            {
                "id": rule_id,
                "name": str(display.get(rule_id, {}).get("name") or rule_id),
                "summary": str(display.get(rule_id, {}).get("summary") or ""),
                "enabled": bool(rule.get("enabled", True)),
                "timeframes": list(rule.get("timeframes") or []),
                "evaluate_on": list(rule.get("evaluate_on") or []),
                "execution": "next_open",
                "actions": [
                    str(action.get("type"))
                    for action in (actions if isinstance(actions, list) else [])
                    if isinstance(action, dict)
                ],
                "machine_states": sorted(states) if isinstance(states, dict) else [],
            }
        )
    return output


def _comparable_ts(ts: datetime) -> datetime:
    """统一到同一基准比较时间戳（生产朴素本地时间；测试/历史可能带 tz）。

    只去掉 tzinfo 用于比较，不做时区换算（容器 TZ=Asia/Shanghai，AGENTS #1）。
    """
    return ts.replace(tzinfo=None)


def _minutes(bar: Bar) -> timedelta:
    return timedelta(minutes=bar.interval_minutes)


def _is_non_final_bar(bar: Bar) -> bool:
    """F-82 行情门禁：provisional/partial/final!=True 均视为不可决策。"""
    return bar.provisional or bar.partial or bar.final is not True


__all__ = [
    "EXECUTION_PRICE_SOURCE",
    "EXECUTION_TTL",
    "IR_ENGINE_VERSION",
    "IrBacktestConfig",
    "IrBacktestEngine",
    "IrBacktestResult",
    "build_ir_report",
]
