"""Strategy IR v1 回测运行时（内存实现，与实盘共用事件/评估/ownership 语义）。

本模块实现 B8-B 的**回测部分**，不访问 DB/Redis/网络：

- **事件时钟**：bar 的 ``close_ts = ts + interval`` 是事件时间；排序键
  ``(close_ts, phase_rank, timeframe_minutes, symbol, rule_id)``，同一时刻
  执行成交先于信号评估（INV-RT-04）。
- **只用闭合 bar / as-of 对齐**：只消费 ``final is True`` 的 bar；跨周期条件
  读取 ``close_ts <= event_ts`` 的最近闭合 bar；最近 bar 距事件超过
  ``2 × interval`` 时返回 ``UNKNOWN`` 并标记 ``DATA_GAP``（INV-RT-02/03）。
- **三值逻辑**：AND/OR/NOT/CMP 按 INV-RT-05；UNKNOWN 一律不触发动作。
- **每 (symbol, rule) 独立状态**：``machine_state/phase/reason/last_bars/
  cooldown/data_gap/error_state`` 全部隔离，单品种异常不阻断其他品种。
- **持仓归属**：开仓成交后 ownership 归开仓规则，平到 0 释放；同品种只允许
  一个活动 ownership（``stack=false``），规则不得平其他规则持仓。
- **next_open 单根执行窗口**：信号只创建 PENDING intent，只活到紧邻下一根
  执行 bar 的事务时刻；执行 bar 缺失/不可交易/行情异常立即取消，**无 TTL**。
- **无未来函数**：每次求值记录所用各周期 bar 的 ``close_ts``，断言全部
  ``<= event_ts``；违规抛 ``LookaheadViolation``。

状态事件与 ``strategy_state_events`` 同 schema（设计 §8.1）；回测由上层写入
``timeline.parquet``（§8.5），不直接写交易库。``BAR_EVALUATED`` 默认不产生，
避免时间线写放大。
"""

from __future__ import annotations

import json
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal

from futures_trading.common.cost_contract import CloseBucket, CostSource
from futures_trading.common.instrument import SHFE_LIKE_EXCHANGES, Instrument
from futures_trading.common.order_contract import Direction, Offset

from .....common.contract_key import contract_key as _contract_key
from .....common.errors import ValidationError
from .....common.market_data_dto import Bar
from .....common.trading_calendar import trading_day_of
from .....common.types import ZERO, Price, Quantity
from ....domain.roll_policy import ProtectiveSpec, RollInput, RollPolicy
from ....domain.service.cost_model import CostModel, cost_snapshot_hash, profile_report_value
from ....domain.strategy_contract import FLAT_STATE, STOP_KINDS, TIMEFRAME_MINUTES, as_decimal, timeframe_minutes
from ....domain.strategy_ir.indicators import compute_indicator
from ...roll import RollEvent

TRUE = "TRUE"
FALSE = "FALSE"
UNKNOWN = "UNKNOWN"

# INV-RT-04：事件 phase 排序（换月 < 执行成交 < 保护单 < 信号评估 < 持久化）。
PHASE_ROLL = 0
PHASE_EXECUTION = 1
PHASE_PROTECTION = 2
PHASE_SIGNAL = 3
PHASE_PERSIST = 4

# INV-RT-03：最近闭合 bar 距事件超过 2 个周期即视为数据缺口。
STALE_GAP_MULTIPLIER = 2
# 回测中状态事件的时间线违规最多保留的样本数（避免异常报告无限增长）。
MAX_LOOKAHEAD_VIOLATIONS = 50

_TF_BY_MINUTES: dict[int, str] = {minutes: tf for tf, minutes in TIMEFRAME_MINUTES.items()}
# 已登记 bar 来源的保留上限（够覆盖一次重连重放窗口）
_MAX_BAR_SOURCES = 4096


class LookaheadViolation(ValidationError):
    """回测读取了 ``close_ts > event_ts`` 的未来 bar（INV-RT-11）。

    违规时整个回测任务必须 FAILED，不得产出成功报告。
    """

    def __init__(self, message: str, *, violations: list[dict[str, object]] | None = None) -> None:
        super().__init__(message)
        self.violations = list(violations or [])


@dataclass(frozen=True)
class IrEvent:
    """结构化状态事件（与 ``strategy_state_events`` 同字段语义）。"""

    seq: int
    event_type: str
    severity: str
    ts: datetime
    bar_close_ts: datetime | None
    symbol: str | None
    rule_id: str | None
    timeframe: str | None
    machine_state: str | None
    phase: str | None
    intent_id: str | None
    intent_status: str | None
    payload: dict[str, object]
    reason: str | None

    def to_dict(self) -> dict[str, object]:
        """时间线行（Parquet 列 + API 事件体）。"""
        return {
            "seq": self.seq,
            "event_type": self.event_type,
            "severity": self.severity,
            "ts": self.ts,
            "bar_close_ts": self.bar_close_ts,
            "symbol": self.symbol,
            "rule_id": self.rule_id,
            "timeframe": self.timeframe,
            "machine_state": self.machine_state,
            "phase": self.phase,
            "intent_id": self.intent_id,
            "intent_status": self.intent_status,
            "payload": dict(self.payload),
            "payload_json": json.dumps(self.payload, ensure_ascii=False, default=str),
            "reason": self.reason,
        }


@dataclass
class IrOwnership:
    """持仓归属（活动记录；平到 0 置 ``released_at``）。

    换月（INV-ROLL-11）：平旧腿成交**不递减** ``remaining_qty``，只累加
    ``closed_for_roll_qty``；开新成交后才把 ``contract`` 指向新合约并重设
    ``remaining_qty``，避免平旧触发普通 FLAT 释放。
    """

    rule_id: str
    contract: str
    direction: str
    opened_qty: Decimal
    remaining_qty: Decimal
    acquired_at: datetime
    released_at: datetime | None = None
    release_reason: str | None = None
    closed_for_roll_qty: Decimal = ZERO


@dataclass
class IrIntent:
    """OrderIntent（回测内存对象，状态与设计 §6 一致）。"""

    intent_id: str
    intent_key: str
    rule_id: str
    symbol: str
    contract: str
    action: str
    direction: str
    quantity: Decimal
    signal_bar_close_ts: datetime
    signal_bar_close: Decimal
    signal_timeframe: str
    execution_timeframe: str
    execution_open_ts: datetime
    reason: str | None = None
    status: str = "PENDING"
    stop: dict[str, object] | None = None
    take_profit: dict[str, object] | None = None
    protection: str | None = None
    # CTP-C：信号 bar 来源（ctp/tq/tq_fallback）；回测未注入时为 None
    bar_source: str | None = None


@dataclass
class IrProtection:
    """回测本地保护单（止损/止盈，不进入 PENDING intent 队列）。

    保护单在开仓成交后按信号时刻 ATR/价格注册，按执行 bar 的 high/low 触发；
    触发后走与规则 CLOSE 相同的成交/归属释放路径，并在事件与成交行标记
    ``protection=STOP_LOSS|TAKE_PROFIT``，便于报告统计生效情况。
    """

    rule_id: str
    symbol: str
    contract: str
    direction: str
    quantity: Decimal
    intent_id: str
    stop_price: Decimal | None = None
    stop_kind: str | None = None
    take_profit_price: Decimal | None = None
    take_profit_kind: str | None = None



@dataclass
class _RuleState:
    """单个 ``(symbol, rule)`` 的独立状态。"""

    machine_state: str | None = None
    phase: str | None = None
    reason: str | None = None
    last_bars: dict[str, datetime] = field(default_factory=dict)
    cooldown: dict[str, int] = field(default_factory=dict)
    data_gap: bool = False
    error_state: str = "NORMAL"
    last_condition: str | None = None
    last_evaluated_by_tf: dict[str, datetime] = field(default_factory=dict)


@dataclass
class _Position:
    """回测账户持仓（同合约单向；v1 不支持锁仓）。"""

    symbol: str
    contract: str
    direction: Direction
    quantity: Decimal
    avg_price: Decimal
    multiplier: Decimal


@dataclass(frozen=True)
class ConditionResult:
    """条件树求值结果（三值 + 用到的 bar + 数据缺口标记）。"""

    value: str
    used_bars: list[tuple[str, datetime]] = field(default_factory=list)
    data_gap: bool = False


class _IndicatorSeries:
    """单指标/单 (symbol,tf) 的增量序列（每根闭合 bar 追加一个值）。

    缓存键含 ``(symbol, tf, indicator, params, bar_close_ts)``；同一事件重复
    求值返回同一值（INV-RT-10）。序列值允许为 ``None``（lookback 不足）。
    """

    __slots__ = ("name", "params", "interval_minutes", "close_ts", "values", "state")

    def __init__(
        self,
        name: str,
        params: Mapping[str, object],
        interval_minutes: int,
    ) -> None:
        self.name = name
        self.params = dict(params)
        self.interval_minutes = interval_minutes
        self.close_ts: list[datetime] = []
        self.values: list[Decimal | None] = []
        self.state: dict[str, object] = {}

    def append(self, bars: Sequence[Bar]) -> None:
        """按已闭合 bar 顺序追加一根的新值。"""
        bar = bars[-1]
        value = compute_indicator(self.name, self.params, bars, self.state)
        self.close_ts.append(bar.ts + timedelta(minutes=self.interval_minutes))
        self.values.append(value)

    def value_at(self, event_ts: datetime, offset: int = 0) -> tuple[Decimal | None, datetime | None]:
        """``close_ts <= event_ts`` 往前 ``offset`` 根的值与 bar 闭合时间。"""
        pos = bisect_right(self.close_ts, event_ts)
        index = pos - 1 - offset
        if index < 0:
            return None, None
        return self.values[index], self.close_ts[index]

    def latest_close_ts(self, event_ts: datetime) -> datetime | None:
        pos = bisect_right(self.close_ts, event_ts)
        return self.close_ts[pos - 1] if pos else None


class IrRuntime:
    """IR v1 事件运行时（回测内存实现）。"""

    def __init__(
        self,
        *,
        instance_id: str,
        ir: dict[str, object],
        plan: dict[str, object] | None = None,
        bars: Mapping[tuple[str, str], Sequence[Bar]],
        instruments: Mapping[str, Instrument],
        initial_capital: Decimal,
        risk_per_trade_pct: Decimal = Decimal("0.01"),
        cost_model: CostModel | None = None,
        lookahead_check: bool = True,
        position_cap_per_symbol: Quantity | None = None,
    ) -> None:
        if Decimal(initial_capital) <= ZERO:
            raise ValidationError("回测初始资金必须为正")
        self.instance_id = instance_id
        self.ir = dict(ir)
        self.plan = dict(plan or {})
        universe = ir.get("universe")
        if not isinstance(universe, dict) or not isinstance(universe.get("symbols"), list):
            raise ValidationError("IR universe 必须是 {mode, symbols}")
        self._symbols = [str(symbol) for symbol in universe["symbols"]]
        rules = ir.get("rules")
        if not isinstance(rules, list) or not rules:
            raise ValidationError("IR rules 不能为空")
        self._rules: dict[str, dict[str, object]] = {
            str(rule["id"]): dict(rule) for rule in rules if isinstance(rule, dict)
        }
        timeframes = ir.get("timeframes")
        if not isinstance(timeframes, dict) or not isinstance(
            timeframes.get("evaluation"), list
        ):
            raise ValidationError("IR timeframes 必须是 {execution, evaluation}")
        self._execution_tf = str(timeframes.get("execution") or "")
        self._evaluation_tfs = [str(tf) for tf in timeframes["evaluation"]]
        self._exec_minutes = timeframe_minutes(self._execution_tf)
        self._instruments = dict(instruments)
        self._lookahead_enabled = lookahead_check
        # A2：回测成本唯一出口；live（IrLiveRuntime）不产生内存成交，不要求注入。
        self._cost_model = cost_model
        self._commission_total = ZERO
        self._slippage_total = ZERO
        self._margin_peak = ZERO
        self._margin_rejects = 0
        self._initial_capital = Decimal(initial_capital)
        self._balance = Decimal(initial_capital)
        self._risk_per_trade_pct = Decimal(risk_per_trade_pct)
        # 换月新仓的单品种上限余额（INV-ROLL-4/23）。None = 调用方未提供，
        # 运行时再尝试从 IR risk.max_symbol_margin_pct 反推（见 _roll_position_cap）。
        self._position_cap_per_symbol = (
            None
            if position_cap_per_symbol is None
            else Quantity(Decimal(position_cap_per_symbol))
        )

        # 参数解析顺序：规则 params > 顶层 params > schema.default（INV-IR-09）。
        schema_value = ir.get("params_schema")
        self._params_schema: dict[str, dict[str, object]] = {
            str(name): dict(field)
            for name, field in (schema_value.items() if isinstance(schema_value, dict) else ())
            if isinstance(field, dict)
        }
        params_value = ir.get("params")
        self._top_params: dict[str, object] = (
            dict(params_value) if isinstance(params_value, dict) else {}
        )
        self._rule_params: dict[str, dict[str, object]] = {
            rule_id: self._resolve_params(rule) for rule_id, rule in self._rules.items()
        }

        # 行情缓存与指标序列。
        self._closed: dict[tuple[str, str], list[Bar]] = {}
        self._closed_ts: dict[tuple[str, str], list[datetime]] = {}
        self._forming: dict[tuple[str, str], Bar] = {}
        self._last_prices: dict[str, Decimal] = {}
        self._indicator_specs = self._collect_indicator_specs()
        self._series: dict[tuple[str, str, str], _IndicatorSeries] = {}
        for (symbol, tf), specs in self._indicator_specs.items():
            for name, params in specs:
                self._series[self._series_key(symbol, tf, name, params)] = _IndicatorSeries(
                    name, params, timeframe_minutes(tf)
                )

        # 执行 bar 索引：``ts -> bar`` 与按 ts 排序的开盘时刻序列（找 next_open）。
        self._exec_bars: dict[str, dict[datetime, Bar]] = {}
        self._exec_open_ts: dict[str, list[datetime]] = {}
        for (symbol, tf), items in bars.items():
            if tf != self._execution_tf:
                continue
            self._exec_bars[symbol] = {bar.ts: bar for bar in items}
            self._exec_open_ts[symbol] = sorted({bar.ts for bar in items})
        self._exec_close_ts: dict[str, set[datetime]] = {
            symbol: {
                ts + timedelta(minutes=self._exec_minutes) for ts in by_ts
            }
            for symbol, by_ts in self._exec_bars.items()
        }

        # 运行时状态。
        self._states: dict[tuple[str, str], _RuleState] = {}
        self._ownership: dict[str, IrOwnership] = {}
        self._positions: dict[str, _Position] = {}
        # 换月：事件先入队，事件后第一个执行 bar 的 open 平旧开新（INV-ROLL-22）。
        self._roll_policy = RollPolicy()
        self._pending_rolls: dict[str, list[RollEvent]] = {}
        self._roll_events: list[dict[str, object]] = []
        self._pending: dict[tuple[str, str], IrIntent] = {}
        self._protections: dict[str, IrProtection] = {}
        self._protection_stats: dict[str, int] = {
            "registered_stop": 0,
            "registered_take_profit": 0,
            "triggered_stop": 0,
            "triggered_take_profit": 0,
            "rejected": 0,
        }
        self._decided: dict[tuple[str, str, str], datetime] = {}
        self._decided_fingerprint: dict[tuple[str, str, str], tuple[object, ...]] = {}
        # CTP-C：父进程选源后登记的 bar 来源（(symbol, timeframe, ts) → 来源）；
        # 只用于给 LiveIntent 标注，回测/未登记路径保持 None。
        self._bar_sources: OrderedDict[
            tuple[str, str, datetime], str
        ] = OrderedDict()
        self._exec_bar_index: dict[str, int] = {symbol: 0 for symbol in self._symbols}
        self._watermark: datetime | None = None
        self._last_event_ts: datetime | None = None
        self._seq = 0
        self._events: list[IrEvent] = []
        self._trades: list[dict[str, object]] = []
        self._equity_curve: list[tuple[datetime, Decimal]] = []
        self._lookahead_checks = 0
        self._lookahead_violations: list[dict[str, object]] = []
        self._execution_checks = 0
        self._cancelled_reasons: dict[str, int] = {}

    # ------------------------------------------------------------------ 只读属性
    @property
    def events(self) -> list[IrEvent]:
        return list(self._events)

    @property
    def trades(self) -> list[dict[str, object]]:
        return list(self._trades)

    @property
    def equity_curve(self) -> list[tuple[datetime, Decimal]]:
        return list(self._equity_curve)

    @property
    def lookahead_checks(self) -> int:
        return self._lookahead_checks

    @property
    def lookahead_violations(self) -> list[dict[str, object]]:
        return list(self._lookahead_violations)

    @property
    def cancelled_reasons(self) -> dict[str, int]:
        return dict(self._cancelled_reasons)

    @property
    def execution_checks(self) -> int:
        return self._execution_checks

    @property
    def protection_stats(self) -> dict[str, int]:
        """保护单注册/触发统计（报告标注 stop/tp 是否生效）。"""
        return dict(self._protection_stats)

    @property
    def ownership(self) -> dict[str, IrOwnership]:
        """当前活动归属（symbol → ownership；只读副本）。"""
        return {symbol: item for symbol, item in self._ownership.items() if item.released_at is None}

    @property
    def roll_events(self) -> list[dict[str, object]]:
        """换月事件（报告字段与实盘 roll_plans 同构，设计 §13）。"""
        return [dict(row) for row in self._roll_events]

    def equity(self) -> Decimal:
        """账户权益 = 余额 + 持仓浮动盈亏（按最近收盘价 mark-to-market）。"""
        floating = ZERO
        for position in self._positions.values():
            price = self._last_prices.get(position.symbol)
            if price is None:
                continue
            diff = price - position.avg_price
            if position.direction is Direction.SHORT:
                diff = -diff
            floating += diff * position.quantity * position.multiplier
        return self._balance + floating

    def record_equity(self, ts: datetime) -> None:
        self._equity_curve.append((ts, self.equity()))

    def manual_close(
        self,
        symbol: str,
        *,
        quantity: Decimal | None = None,
        ts: datetime | None = None,
    ) -> Decimal:
        """模拟平台手工平仓（INV-OWN-04）：按最近收盘价成交并更新归属。

        手工平仓是平台独立通道，但必须让本规则本品种的 PENDING intent 有明确
        归宿：OPEN 立即 `CANCELLED`（原因 `MANUAL_CLOSE`），CLOSE 标记
        `SUPERSEDED`（手工平仓已替代该平仓意图）。禁止静默 `pop`，否则时间线
        会丢失意图终止原因，且旧 OPEN 可能在下一根 bar 重新开仓。
        """
        ownership = self._ownership.get(symbol)
        position = self._positions.get(ownership.contract) if ownership is not None else None
        if ownership is None or position is None:
            return ZERO
        close_qty = min(quantity or ownership.remaining_qty, ownership.remaining_qty)
        if close_qty <= ZERO:
            return ZERO
        price = self._last_prices.get(symbol, position.avg_price)
        bar_ts = ts or self._watermark or ownership.acquired_at
        self._release_rule_pending_for_manual_close(symbol, ownership.rule_id, bar_ts)
        bar = Bar(
            symbol=symbol,
            interval_minutes=1,
            ts=bar_ts,
            open=Price(price),
            high=Price(price),
            low=Price(price),
            close=Price(price),
            volume=Quantity(ZERO),
            contract=ownership.contract,
        )
        intent = IrIntent(
            intent_id=f"manual-{ownership.rule_id}-{bar_ts.strftime('%Y%m%d%H%M%S')}",
            intent_key=f"manual-{ownership.rule_id}-{symbol}-{bar_ts.isoformat()}",
            rule_id=ownership.rule_id,
            symbol=symbol,
            contract=ownership.contract,
            action="CLOSE",
            direction=ownership.direction,
            quantity=close_qty,
            signal_bar_close_ts=bar_ts,
            signal_bar_close=price,
            signal_timeframe=self._execution_tf,
            execution_timeframe=self._execution_tf,
            execution_open_ts=bar_ts,
            reason="MANUAL",
            status="PENDING",
        )
        self._apply_close(intent, price, position.multiplier, bar, ownership)
        return close_qty

    # ------------------------------------------------------------------ 行情
    def note_bar_source(self, bar: Bar, source: str | None) -> None:
        """登记该 bar 的来源（CTP-C）：父进程选源后调用，回测可不调用。

        来源只用于给关联 intent 标注 ``bar_source``，不改变任何决策/撮合
        语义；未登记时保持 None（旧回测/直接驱动路径）。
        """
        if not source:
            return
        tf = _TF_BY_MINUTES.get(bar.interval_minutes)
        if tf is None:
            return
        key = (bar.symbol, tf, bar.ts)
        self._bar_sources[key] = str(source)
        self._bar_sources.move_to_end(key)
        while len(self._bar_sources) > _MAX_BAR_SOURCES:
            self._bar_sources.popitem(last=False)

    def register_bar(self, bar: Bar) -> bool:
        """登记闭合 bar；forming/迟到/重复 bar 返回 ``False``（不参与决策）。"""
        tf = _TF_BY_MINUTES.get(bar.interval_minutes)
        if tf is None:
            raise ValidationError(f"不支持的 bar 周期：{bar.interval_minutes} 分钟")
        key = (bar.symbol, tf)
        if bar.final is not True:
            self._forming[key] = bar
            return False
        close_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
        if self._watermark is not None and close_ts < self._watermark:
            self._emit(
                "LATE_BAR_DROPPED",
                ts=close_ts,
                bar_close_ts=close_ts,
                symbol=bar.symbol,
                timeframe=tf,
                severity="WARNING",
                payload={"bar_ts": bar.ts, "watermark": self._watermark},
                reason="close_ts 早于事件水位，不重放",
            )
            return False
        bars = self._closed.setdefault(key, [])
        if bars and close_ts <= self._closed_ts[key][-1]:
            if close_ts == self._closed_ts[key][-1] and _fingerprint(bars[-1]) != _fingerprint(bar):
                self._emit(
                    "BAR_FINAL_CONFLICT",
                    ts=close_ts,
                    bar_close_ts=close_ts,
                    symbol=bar.symbol,
                    timeframe=tf,
                    severity="WARNING",
                    payload={"bar_ts": bar.ts},
                    reason="同一 final bar 内容冲突，保留首个决策",
                )
            return False
        bars.append(bar)
        self._closed_ts.setdefault(key, []).append(close_ts)
        self._last_prices[bar.symbol] = Decimal(bar.close)
        for name, params in self._indicator_specs.get(key, ()):
            series = self._series[self._series_key(bar.symbol, tf, name, params)]
            series.append(bars)
        return True

    def advance_to(self, event_ts: datetime) -> None:
        """推进事件水位，并取消已经错过执行窗口的 PENDING intent。"""
        if self._watermark is None or event_ts > self._watermark:
            self._watermark = event_ts
        for intent in list(self._pending.values()):
            if intent.status != "PENDING":
                continue
            deadline = intent.execution_open_ts + timedelta(minutes=self._exec_minutes)
            if deadline > event_ts:
                continue
            if deadline == event_ts and event_ts in self._exec_close_ts.get(intent.symbol, set()):
                # 同一时刻的执行 bar 会先于信号事件处理，留给 on_execution_bar。
                continue
            self._cancel(intent, "EXECUTION_BAR_MISSING", event_ts)

    # ------------------------------------------------------------------ 执行
    def queue_roll_event(self, event: RollEvent) -> None:
        """注入换月事件；在事件之后第一根执行 bar 的 open 执行（INV-ROLL-22）。"""
        self._pending_rolls.setdefault(event.symbol, []).append(event)
        self._emit(
            "ROLL_EVENT_QUEUED",
            ts=event.ts,
            bar_close_ts=event.ts,
            symbol=event.symbol,
            payload={
                "old_contract": event.old_contract,
                "new_contract": event.new_contract,
                "event_ts": event.ts.isoformat(),
            },
            reason="换月事件入队",
        )

    def on_execution_bar(self, bar: Bar) -> None:
        """执行 bar 事件：先换月，再撮合上一信号留下、窗口正好在本次开盘的 intent。"""
        symbol = bar.symbol
        # 保证金峰值按最新价重估：持仓期间也要随 bar close 更新（不只在开仓时）。
        self._last_prices[symbol] = Decimal(bar.close)
        self._update_margin_peak(bar)
        self._apply_pending_rolls(bar)
        self._exec_bar_index[symbol] = self._exec_bar_index.get(symbol, 0) + 1
        for intent in list(self._pending.values()):
            if intent.symbol != symbol or intent.status != "PENDING":
                continue
            if intent.execution_open_ts < bar.ts:
                self._cancel(intent, "EXECUTION_BAR_MISSING", _bar_close_ts(bar))
                continue
            if intent.execution_open_ts != bar.ts:
                continue
            self._execute_intent(intent, bar)
        # 保护单按执行 bar 的 high/low 触发（同一根 bar 开仓后也检查，跳空
        # 按开盘价成交）；只用当前闭合 bar，不读取未来事件。
        self._check_protections(bar)

    def _apply_pending_rolls(self, bar: Bar) -> None:
        """事件后第一根执行 bar（``bar.ts > event.ts``）执行换月并迁移归属。"""
        rows = self._pending_rolls.get(bar.symbol)
        if not rows:
            return
        remaining: list[RollEvent] = []
        for event in rows:
            if _comparable_ts(event.ts) < _comparable_ts(bar.ts):
                self._execute_roll(event, bar)
            else:
                remaining.append(event)
        if remaining:
            self._pending_rolls[bar.symbol] = remaining
        else:
            self._pending_rolls.pop(bar.symbol, None)

    def _execute_roll(self, event: RollEvent, bar: Bar) -> None:
        """按 ``RollPolicy`` 平旧开新并迁移 ownership/保护单（价差迁移）。

        任何无法安全执行的场景都写明确状态（NO_POSITION/CONTRACT_MISMATCH/
        MANUAL_REQUIRED），不静默跳过（INV-ROLL-20）。保护单价差在平旧之前
        先按预期开新成交价校验；不合法则整笔换月不执行，保留旧仓/旧保护单。
        """
        row: dict[str, object] = {
            "symbol": event.symbol,
            "old_contract": event.old_contract,
            "new_contract": event.new_contract,
            "ts": event.ts.isoformat(),
            "event_ts": event.ts.isoformat(),
            "decision_ts": event.ts.isoformat(),
            "exec_bar_ts": bar.ts.isoformat(),
            "qty": "0",
            "direction": "",
            "close_qty": "0",
            "open_qty": "0",
            "close_price": None,
            "open_price": None,
            "reduced_qty": "0",
            "cost": "NOT_APPLICABLE",
            "cost_basis_source": None,
            "position_cap_source": None,
            "trigger_source": "backtest",
            "status": "NO_POSITION",
            "blocked_reasons": [],
        }
        ownership = self._ownership.get(event.symbol)
        position = self._positions.get(ownership.contract) if ownership is not None else None
        if ownership is None or position is None:
            self._roll_events.append(row)
            return
        # B-2：身份比较必须归一（common.contract_key 单一实现）——事件侧
        # CZCE 大写(TA2510)、bar/持仓侧是小写身份键(ta2510)（contract_map
        # 缺失时 bar 保留 parquet 原始标签），原始串相等比较会整笔误判
        # CONTRACT_MISMATCH 且换月不执行。
        if _contract_key(ownership.contract) != _contract_key(event.old_contract):
            row["status"] = "CONTRACT_MISMATCH"
            row["blocked_reasons"] = ["OWNERSHIP_INCONSISTENT"]
            self._roll_events.append(row)
            return

        instrument = self._instruments.get(event.symbol)
        tick_size = Decimal(instrument.tick_size) if instrument is not None else Decimal("1")
        multiplier = Decimal(instrument.multiplier) if instrument is not None else Decimal("1")
        shfe_like = (
            instrument.exchange in SHFE_LIKE_EXCHANGES
            if instrument is not None
            else None
        )
        is_long = ownership.direction == "LONG"
        direction = Direction.LONG if is_long else Direction.SHORT
        protection = self._protections.get(event.symbol)
        if protection is not None and (
            protection.contract != ownership.contract
            or protection.rule_id != ownership.rule_id
        ):
            protection = None

        protectives: list[ProtectiveSpec] = []
        if protection is not None:
            specs = (
                ("STOP_LOSS", protection.stop_price, "LTE" if is_long else "GTE"),
                ("TAKE_PROFIT", protection.take_profit_price, "GTE" if is_long else "LTE"),
            )
            for kind, trigger, trigger_when in specs:
                if trigger is None:
                    continue
                protectives.append(
                    ProtectiveSpec(
                        protective_id=f"{protection.intent_id}:{kind}",
                        kind=kind,
                        trigger_price=Decimal(trigger),
                        trigger_when=trigger_when,
                        quantity=Quantity(Decimal(position.quantity)),
                        position_direction=direction,
                        instance_id=ownership.rule_id,
                        oco_group=f"{protection.intent_id}:OCO",
                    )
                )

        # INV-ROLL-4/23：新仓受策略单品种上限余额约束。IR v1 没有显式
        # position_cap 字段，取 IR risk.max_symbol_margin_pct + 合约保证金率
        # 反推手数；取不到时明确记录来源 NOT_CONFIGURED，不静默当作有上限。
        position_cap, cap_source = self._roll_position_cap(event.symbol, bar, multiplier)
        row["position_cap_source"] = cap_source

        decision = self._roll_policy.decide(
            RollInput(
                symbol=event.symbol,
                old_contract=ownership.contract,
                new_contract=event.new_contract,
                direction=direction,
                net_qty=Quantity(Decimal(position.quantity)),
                strategy_qty=Quantity(Decimal(ownership.remaining_qty)),
                manual_qty=Quantity(ZERO),
                today_qty=Quantity(Decimal(ownership.remaining_qty)),
                yesterday_qty=Quantity(ZERO),
                position_cap_remaining=position_cap,
                protectives=tuple(protectives),
                cost_basis_price=position.avg_price,
                quote_ready=True,
                shfe_like=shfe_like,
            )
        )
        row["qty"] = str(decision.planned_qty)
        row["direction"] = ownership.direction
        row["close_qty"] = str(decision.close_qty)
        row["open_qty"] = str(decision.open_qty)
        row["reduced_qty"] = str(decision.reduced_qty)
        row["cost_basis_source"] = decision.cost_basis_source
        row["blocked_reasons"] = list(decision.blocked_reasons)
        if decision.manual_required or not decision.executable or decision.close_qty <= ZERO:
            row["status"] = (
                decision.initial_status if decision.close_qty > ZERO else "NO_ROLLABLE_QTY"
            )
            self._roll_events.append(row)
            return

        close_side = Direction.SHORT if is_long else Direction.LONG
        close_price = Decimal(self._execution_price(Decimal(bar.open), close_side, tick_size))
        open_price = Decimal(self._execution_price(Decimal(bar.open), direction, tick_size))
        commission_before = self._commission_total
        self._slippage_total += (
            abs(close_price - Decimal(bar.open)) * multiplier * decision.close_qty
        )
        migrated: dict[str, Decimal] = {}
        for plan in decision.protective_plans:
            resolved = plan.resolve(open_price, tick_size=tick_size)
            if resolved.price is None:
                # 价差不合法：不平旧、不迁移，保留旧仓与旧保护单，转人工。
                reasons = row["blocked_reasons"]
                blocked = list(reasons) if isinstance(reasons, list) else []
                blocked.append(resolved.reason or "PROTECTIVE_PRICE_INVALID")
                row["status"] = "MANUAL_REQUIRED"
                row["blocked_reasons"] = blocked
                self._roll_events.append(row)
                return
            migrated[plan.kind] = Decimal(resolved.price)

        # 移仓期间该规则本品种的意图不得执行（INV-ROLL-10）。
        for pending in list(self._pending.values()):
            if pending.symbol == event.symbol and pending.status == "PENDING":
                self._cancel(pending, "ROLL_IN_PROGRESS", _bar_close_ts(bar))

        stamp = event.ts.strftime("%Y%m%d%H%M")
        close_intent = IrIntent(
            intent_id=f"roll-close-{event.symbol}-{stamp}",
            intent_key=f"roll-close:{event.symbol}:{stamp}",
            rule_id=ownership.rule_id,
            symbol=event.symbol,
            contract=ownership.contract,
            action="CLOSE",
            direction=ownership.direction,
            quantity=decision.close_qty,
            signal_bar_close_ts=event.ts,
            signal_bar_close=Decimal(bar.open),
            signal_timeframe=self._execution_tf,
            execution_timeframe=self._execution_tf,
            execution_open_ts=bar.ts,
            reason="ROLL",
        )
        # 先平旧、后开新（INV-ROLL-3）；成交价均为执行 bar open ± 滑点。
        # 换月走专用 apply 路径：平旧不递减 remaining_qty、不释放 ownership、
        # 不写 cooldown（INV-ROLL-11，与实盘 ownership 迁移语义一致）。
        self._apply_roll_close(close_intent, close_price, multiplier, bar, ownership)
        if decision.open_qty > ZERO:
            open_intent = IrIntent(
                intent_id=f"roll-open-{event.symbol}-{stamp}",
                intent_key=f"roll-open:{event.symbol}:{stamp}",
                rule_id=ownership.rule_id,
                symbol=event.symbol,
                contract=event.new_contract,
                action="OPEN",
                direction=ownership.direction,
                quantity=decision.open_qty,
                signal_bar_close_ts=event.ts,
                signal_bar_close=Decimal(bar.open),
                signal_timeframe=self._execution_tf,
                execution_timeframe=self._execution_tf,
                execution_open_ts=bar.ts,
                reason="ROLL",
            )
            if not self._apply_roll_open(open_intent, open_price, multiplier, bar, ownership):
                # 开新被保证金拒绝：旧腿已平、新腿未建，按 ROLL_FLAT 释放归属。
                row["status"] = "MARGIN_INSUFFICIENT"
                self._release_roll_ownership(ownership, event.symbol, open_intent, bar)
                row["close_price"] = str(close_price)
                row["open_price"] = None
                row["cost"] = str(self._commission_total - commission_before)
                self._roll_events.append(row)
                return
            self._slippage_total += (
                abs(open_price - Decimal(bar.open)) * multiplier * decision.open_qty
            )
            if migrated:
                self._protections[event.symbol] = IrProtection(
                    rule_id=ownership.rule_id,
                    symbol=event.symbol,
                    contract=event.new_contract,
                    direction=ownership.direction,
                    quantity=decision.open_qty,
                    intent_id=open_intent.intent_id,
                    stop_price=migrated.get("STOP_LOSS"),
                    stop_kind=protection.stop_kind if protection is not None else None,
                    take_profit_price=migrated.get("TAKE_PROFIT"),
                    take_profit_kind=(
                        protection.take_profit_kind if protection is not None else None
                    ),
                )
                self._emit(
                    "PROTECTION_MIGRATED",
                    ts=_bar_close_ts(bar),
                    bar_close_ts=_bar_close_ts(bar),
                    symbol=event.symbol,
                    rule_id=ownership.rule_id,
                    timeframe=self._execution_tf,
                    payload={
                        "old_contract": event.old_contract,
                        "new_contract": event.new_contract,
                        "new_fill_avg": str(open_price),
                        "stop_price": (
                            str(migrated["STOP_LOSS"])
                            if "STOP_LOSS" in migrated
                            else None
                        ),
                        "take_profit_price": (
                            str(migrated["TAKE_PROFIT"])
                            if "TAKE_PROFIT" in migrated
                            else None
                        ),
                    },
                    reason="保护单价差迁移",
                )
            row["status"] = "EXECUTED"
        else:
            # 超策略上限缩量到 0：旧仓全平后按设计 §9 释放 ownership
            # （release_reason=ROLL_FLAT，不是普通 FLAT）。
            self._release_roll_ownership(ownership, event.symbol, close_intent, bar)
            row["status"] = "EXECUTED"
        row["close_price"] = str(close_price)
        row["open_price"] = str(open_price) if decision.open_qty > ZERO else None
        row["cost"] = str(self._commission_total - commission_before)
        self._emit(
            "ROLL_EXECUTED",
            ts=_bar_close_ts(bar),
            bar_close_ts=_bar_close_ts(bar),
            symbol=event.symbol,
            rule_id=ownership.rule_id,
            timeframe=self._execution_tf,
            payload={
                "old_contract": event.old_contract,
                "new_contract": event.new_contract,
                "qty": str(decision.planned_qty),
                "close_qty": str(decision.close_qty),
                "open_qty": str(decision.open_qty),
                "reduced_qty": str(decision.reduced_qty),
                "close_price": str(close_price),
                "open_price": str(open_price),
            },
            reason="换月执行",
        )
        self._roll_events.append(row)

    def _execute_intent(self, intent: IrIntent, bar: Bar) -> None:
        # INV-EX-01：执行只能发生在信号 bar 之后；成交 bar 的开盘不得早于信号收盘。
        if bar.ts < intent.signal_bar_close_ts or _bar_close_ts(bar) < intent.signal_bar_close_ts:
            raise LookaheadViolation(
                f"执行 bar 早于信号：{intent.symbol} bar.ts={bar.ts.isoformat()} "
                f"signal_close={intent.signal_bar_close_ts.isoformat()}",
                violations=[
                    {
                        "symbol": intent.symbol,
                        "rule_id": intent.rule_id,
                        "bar_ts": bar.ts,
                        "signal_bar_close_ts": intent.signal_bar_close_ts,
                    }
                ],
            )
        self._execution_checks += 1
        state = self._states.get(self._state_key(intent.symbol, intent.rule_id))
        if intent.action == "OPEN" and state is not None and state.data_gap:
            # 数据缺口只允许平仓（设计 §5.6）：执行前再校验一次，防止缺口在
            # intent 创建后由其他评估周期置位而漏取消。
            self._cancel(intent, "DATA_GAP", _bar_close_ts(bar))
            return
        if bar.volume is None or Decimal(bar.volume) <= ZERO or Decimal(bar.open) <= ZERO:
            self._cancel(intent, "MARKET_NOT_TRADABLE", _bar_close_ts(bar))
            return
        if (
            Decimal(bar.high) <= ZERO
            or Decimal(bar.low) <= ZERO
            or Decimal(bar.close) <= ZERO
            or Decimal(bar.high) < Decimal(bar.low)
        ):
            self._cancel(intent, "MARKET_ABNORMAL", _bar_close_ts(bar))
            return
        instrument = self._instruments.get(intent.symbol)
        multiplier = Decimal(instrument.multiplier) if instrument is not None else Decimal("1")
        tick_size = Decimal(instrument.tick_size) if instrument is not None else Decimal("1")
        if intent.action == "OPEN":
            if intent.symbol in self._ownership:
                self._cancel(intent, "POSITION_HELD_BLOCKED", _bar_close_ts(bar))
                return
            side = Direction.LONG if intent.direction == "LONG" else Direction.SHORT
            price = self._execution_price(Decimal(bar.open), side, tick_size)
            if not self._apply_open(intent, price, multiplier, bar):
                return
            self._slippage_total += (
                abs(price - Decimal(bar.open)) * multiplier * intent.quantity
            )
            return
        ownership = self._ownership.get(intent.symbol)
        if ownership is None or ownership.rule_id != intent.rule_id:
            self._cancel(intent, "NO_POSITION", _bar_close_ts(bar))
            return
        side = Direction.SHORT if intent.direction == "LONG" else Direction.LONG
        price = self._execution_price(Decimal(bar.open), side, tick_size)
        quantity = min(intent.quantity, ownership.remaining_qty)
        self._apply_close(intent, price, multiplier, bar, ownership)
        self._slippage_total += abs(price - Decimal(bar.open)) * multiplier * quantity

    def _fill_open(
        self, intent: IrIntent, price: Decimal, multiplier: Decimal, bar: Bar
    ) -> bool:
        """开仓账务公共部分：保证金/持仓/手续费/成交流水/意图终态。

        不处理 ownership、cooldown 与状态事件——普通开仓见 ``_apply_open``，
        换月开新见 ``_apply_roll_open``（INV-ROLL-11）。保证金不足返回 False
        并取消 intent（INV-COST-9：拒绝该笔并计数，不静默缩量）。
        """
        quantity = intent.quantity
        if not self._margin_available(intent, price, multiplier, bar):
            self._margin_rejects += 1
            self._cancel(intent, "MARGIN_INSUFFICIENT", _bar_close_ts(bar))
            return False
        direction = Direction.LONG if intent.direction == "LONG" else Direction.SHORT
        self._positions[intent.contract] = _Position(
            symbol=intent.symbol,
            contract=intent.contract,
            direction=direction,
            quantity=quantity,
            avg_price=price,
            multiplier=multiplier,
        )
        commission, fee_detail = self._commission(
            intent, Offset.OPEN, price, quantity, multiplier, bar, None
        )
        self._balance -= Decimal(commission)
        self._trades.append(
            self._trade_row(
                intent,
                "OPEN",
                price,
                quantity,
                commission,
                None,
                bar,
                slippage_cost=abs(price - Decimal(bar.open)) * multiplier * quantity,
                fee_detail=fee_detail,
            )
        )
        self._update_margin_peak(bar)
        intent.status = "EXECUTED"
        self._drop_pending(intent)
        return True

    def _apply_open(
        self, intent: IrIntent, price: Decimal, multiplier: Decimal, bar: Bar
    ) -> bool:
        if not self._fill_open(intent, price, multiplier, bar):
            return False
        quantity = intent.quantity
        self._ownership[intent.symbol] = IrOwnership(
            rule_id=intent.rule_id,
            contract=intent.contract,
            direction=intent.direction,
            opened_qty=quantity,
            remaining_qty=quantity,
            acquired_at=bar.ts,
        )
        self._states[self._state_key(intent.symbol, intent.rule_id)].cooldown[
            "last_open_index"
        ] = self._exec_bar_index.get(intent.symbol, 0)
        self._emit(
            "INTENT_EXECUTED",
            ts=_bar_close_ts(bar),
            bar_close_ts=_bar_close_ts(bar),
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            intent=intent,
            payload={
                "action": "OPEN",
                "price": str(price),
                "quantity": str(quantity),
                "execution_price_source": "bar_open",
                "signal_bar_close_ts": intent.signal_bar_close_ts,
                "execution_open_ts": intent.execution_open_ts,
            },
            reason=intent.reason,
        )
        self._emit(
            "OWNERSHIP_ACQUIRED",
            ts=_bar_close_ts(bar),
            bar_close_ts=_bar_close_ts(bar),
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            intent=intent,
            payload={
                "contract": intent.contract,
                "direction": intent.direction,
                "quantity": str(quantity),
            },
            reason=intent.reason,
        )
        self._register_protections(intent, price, bar)
        return True

    def _apply_roll_open(
        self,
        intent: IrIntent,
        price: Decimal,
        multiplier: Decimal,
        bar: Bar,
        ownership: IrOwnership,
    ) -> bool:
        """换月开新成交：同一 ownership 行迁移到新合约（INV-ROLL-11）。

        ``remaining_qty`` = 策略组实际开新成交量（缩量时小于计划）；清
        ``closed_for_roll_qty``；**不写** cooldown，也**不发**普通
        ``OWNERSHIP_ACQUIRED``/``INTENT_EXECUTED``（由 ``ROLL_EXECUTED`` 记录）。
        """
        if not self._fill_open(intent, price, multiplier, bar):
            return False
        quantity = intent.quantity
        ownership.contract = intent.contract
        ownership.opened_qty = quantity
        ownership.remaining_qty = quantity
        # 开新成交即新仓建立日：不更新会让同日平仓被 ``_close_bucket`` 判成
        # YESTERDAY，SHFE 平今/平昨费率取反（INV-COST-5）。
        ownership.acquired_at = bar.ts
        ownership.closed_for_roll_qty = ZERO
        ownership.released_at = None
        ownership.release_reason = None
        return True

    def _fill_close(
        self,
        intent: IrIntent,
        price: Decimal,
        multiplier: Decimal,
        bar: Bar,
        quantity: Decimal,
        close_bucket: CloseBucket,
    ) -> tuple[Decimal, Decimal] | None:
        """平仓账务公共部分：盈亏/手续费/持仓/成交流水/意图终态。

        不处理 ownership 递减、释放与 cooldown——普通平仓见 ``_apply_close``，
        换月平旧见 ``_apply_roll_close``（INV-ROLL-11）。
        """
        position = self._positions.get(intent.contract)
        if position is None or quantity <= ZERO:
            self._cancel(intent, "NO_POSITION", _bar_close_ts(bar))
            return None
        diff = price - position.avg_price
        if position.direction is Direction.SHORT:
            diff = -diff
        realized = diff * quantity * multiplier
        commission, fee_detail = self._commission(
            intent, Offset.CLOSE, price, quantity, multiplier, bar, close_bucket
        )
        self._balance += realized - Decimal(commission)
        position.quantity -= quantity
        if position.quantity <= ZERO:
            self._positions.pop(intent.contract, None)
        self._trades.append(
            self._trade_row(
                intent,
                "CLOSE",
                price,
                quantity,
                commission,
                realized,
                bar,
                slippage_cost=abs(price - Decimal(bar.open)) * multiplier * quantity,
                fee_detail=fee_detail,
            )
        )
        intent.status = "EXECUTED"
        self._drop_pending(intent)
        return quantity, realized

    def _apply_close(
        self,
        intent: IrIntent,
        price: Decimal,
        multiplier: Decimal,
        bar: Bar,
        ownership: IrOwnership,
    ) -> None:
        quantity = min(intent.quantity, ownership.remaining_qty)
        filled = self._fill_close(
            intent, price, multiplier, bar, quantity, self._close_bucket(ownership, bar)
        )
        if filled is None:
            return
        quantity, realized = filled
        ownership.remaining_qty -= quantity
        state = self._states[self._state_key(intent.symbol, intent.rule_id)]
        state.cooldown["last_close_index"] = self._exec_bar_index.get(intent.symbol, 0)
        payload = {
            "action": "CLOSE",
            "price": str(price),
            "quantity": str(quantity),
            "realized_pnl": str(realized),
            "execution_price_source": "bar_open",
            "signal_bar_close_ts": intent.signal_bar_close_ts,
            "execution_open_ts": intent.execution_open_ts,
        }
        if intent.protection is not None:
            payload["protection"] = intent.protection
        self._emit(
            "INTENT_EXECUTED",
            ts=_bar_close_ts(bar),
            bar_close_ts=_bar_close_ts(bar),
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            intent=intent,
            payload=payload,
            reason=intent.reason,
        )
        if ownership.remaining_qty <= ZERO:
            ownership.remaining_qty = ZERO
            ownership.released_at = _bar_close_ts(bar)
            ownership.release_reason = "FLAT"
            self._ownership.pop(intent.symbol, None)
            self._emit(
                "OWNERSHIP_RELEASED",
                ts=_bar_close_ts(bar),
                bar_close_ts=_bar_close_ts(bar),
                symbol=intent.symbol,
                rule_id=intent.rule_id,
                timeframe=intent.signal_timeframe,
                intent=intent,
                payload={"release_reason": "FLAT", "contract": intent.contract},
                reason="平到 0 释放归属",
            )

    def _apply_roll_close(
        self,
        intent: IrIntent,
        price: Decimal,
        multiplier: Decimal,
        bar: Bar,
        ownership: IrOwnership,
    ) -> None:
        """换月平旧成交：只累加 ``closed_for_roll_qty``（INV-ROLL-11）。

        **不递减** ``remaining_qty``、不释放 ownership（避免与实盘不一致的
        假 FLAT 事件），**不写** cooldown（否则换月后 N 根内策略 CLOSE 被误拦）。
        """
        quantity = min(intent.quantity, ownership.remaining_qty)
        filled = self._fill_close(
            intent, price, multiplier, bar, quantity, self._close_bucket(ownership, bar)
        )
        if filled is None:
            return
        quantity, _realized = filled
        ownership.closed_for_roll_qty += quantity

    def _release_roll_ownership(
        self, ownership: IrOwnership, symbol: str, intent: IrIntent, bar: Bar
    ) -> None:
        """超限缩量到 0：旧腿全平后按设计 §9 释放归属（``ROLL_FLAT``）。"""
        contract = ownership.contract
        ownership.remaining_qty = ZERO
        ownership.released_at = _bar_close_ts(bar)
        ownership.release_reason = "ROLL_FLAT"
        self._ownership.pop(symbol, None)
        self._emit(
            "OWNERSHIP_RELEASED",
            ts=_bar_close_ts(bar),
            bar_close_ts=_bar_close_ts(bar),
            symbol=symbol,
            rule_id=ownership.rule_id,
            timeframe=intent.signal_timeframe,
            intent=intent,
            payload={"release_reason": "ROLL_FLAT", "contract": contract},
            reason="换月缩量到 0 释放归属",
        )

    def _roll_position_cap(
        self, symbol: str, bar: Bar, multiplier: Decimal
    ) -> tuple[Quantity | None, str]:
        """换月新仓的单品种上限余额与来源（INV-ROLL-4/23）。

        优先用调用方显式传入的实例上限；否则由 IR ``risk.max_symbol_margin_pct``
        × 初始资金 / (执行价 × 乘数 × 保证金率) 反推手数。任何输入缺失都返回
        ``None`` + ``NOT_CONFIGURED``，由 roll event 显式记录来源，不静默当作
        有上限。
        """
        if self._position_cap_per_symbol is not None:
            return self._position_cap_per_symbol, "INSTANCE_RISK_LIMITS"
        risk = self.ir.get("risk")
        pct = risk.get("max_symbol_margin_pct") if isinstance(risk, Mapping) else None
        instrument = self._instruments.get(symbol)
        margin_rate = (
            Decimal(instrument.margin_rate) if instrument is not None else ZERO
        )
        price = Decimal(bar.open)
        ratio = as_decimal(pct)
        if (
            ratio is None
            or ratio <= ZERO
            or margin_rate <= ZERO
            or price <= ZERO
            or multiplier <= ZERO
        ):
            return None, "NOT_CONFIGURED"
        per_lot = price * multiplier * margin_rate
        cap = (self._initial_capital * ratio / per_lot).to_integral_value(
            rounding=ROUND_FLOOR
        )
        return Quantity(cap), "IR_RISK_MARGIN"

    def _trade_row(
        self,
        intent: IrIntent,
        offset: str,
        price: Decimal,
        quantity: Decimal,
        commission: Decimal,
        realized: Decimal | None,
        bar: Bar,
        *,
        slippage_cost: Decimal = ZERO,
        fee_detail: dict[str, object] | None = None,
    ) -> dict[str, object]:
        return {
            "order_id": intent.intent_id,
            "instance_id": self.instance_id,
            "symbol": intent.symbol,
            "contract": intent.contract,
            "direction": intent.direction,
            "offset": offset,
            "quantity": quantity,
            "price": price,
            "commission": commission,
            "slippage_cost": slippage_cost,
            "fee_detail": fee_detail,
            "pnl": realized,
            "ts": bar.ts,
            "bar_ts": bar.ts,
            "balance": self._balance,
            "intent_id": intent.intent_id,
            "signal_bar_close_ts": intent.signal_bar_close_ts,
            "protection": intent.protection,
        }

    # ------------------------------------------------------------------ 成本（A2）

    def _execution_price(
        self, intended: Decimal, direction: Direction, tick_size: Decimal
    ) -> Decimal:
        """成交价：CostModel 滑点（默认 NONE → 原价）。缺少模型即 fail-closed。"""
        if self._cost_model is None:
            raise ValidationError("IR 回测必须注入 CostModel（成本口径不能静默回退）")
        return Decimal(
            self._cost_model.slippage_price(Price(intended), direction, tick_size)
        )

    def _commission(
        self,
        intent: IrIntent,
        offset: Offset,
        price: Decimal,
        quantity: Decimal,
        multiplier: Decimal,
        bar: Bar,
        close_bucket: CloseBucket | None,
    ) -> tuple[Decimal, dict[str, object] | None]:
        """单笔成交手续费 + 明细：唯一出口 ``CostModel``；累计到报告 cost 块。"""
        if self._cost_model is None:
            raise ValidationError("IR 回测必须注入 CostModel（成本口径不能静默回退）")
        detail = self._cost_model.commission_detail(
            offset,
            close_bucket,
            price,
            quantity,
            multiplier,
            symbol=intent.symbol,
            trade_date=self._trading_date(bar.ts),
        )
        self._commission_total += detail.total
        return detail.total, detail.to_dict()

    def _trading_date(self, moment: datetime) -> date:
        """交易日期（与 common.trading_calendar 同源，周五夜盘归下周一）。"""
        return trading_day_of(moment)

    def _close_bucket(self, ownership: IrOwnership, bar: Bar) -> CloseBucket:
        """今昨桶：开仓交易日 == 平仓交易日 → 平今，否则平昨（IR 不加仓）。"""
        if self._trading_date(ownership.acquired_at) == self._trading_date(bar.ts):
            return CloseBucket.TODAY
        return CloseBucket.YESTERDAY

    def _update_margin_peak(self, bar: Bar) -> None:
        if self._cost_model is None:
            return
        self._margin_peak = max(
            self._margin_peak, self._occupied_margin(trading_day_of(bar.ts))
        )

    def _occupied_margin(self, trade_date: date) -> Decimal:
        if self._cost_model is None:
            return ZERO
        total = ZERO
        for position in self._positions.values():
            price = self._last_prices.get(position.symbol)
            if price is None:
                price = position.avg_price
            total += Decimal(
                self._cost_model.margin_required(
                    price,
                    position.quantity,
                    position.multiplier,
                    trade_date,
                    symbol=position.symbol,
                )
            )
        return total

    def _margin_available(
        self, intent: IrIntent, price: Decimal, multiplier: Decimal, bar: Bar
    ) -> bool:
        """开仓前可用保证金校验（INV-COST-9）；不足拒绝并计数，不静默缩量。"""
        if self._cost_model is None:
            raise ValidationError("IR 回测必须注入 CostModel（成本口径不能静默回退）")
        trade_date = self._trading_date(bar.ts)
        required = Decimal(
            self._cost_model.margin_required(
                price, intent.quantity, multiplier, trade_date, symbol=intent.symbol
            )
        )
        fee = Decimal(
            self._cost_model.commission(
                Offset.OPEN,
                None,
                price,
                intent.quantity,
                multiplier,
                symbol=intent.symbol,
                trade_date=trade_date,
            )
        )
        return self.equity() - self._occupied_margin(trade_date) >= required + fee

    def cost_report(self, *, roll_cost: Decimal = ZERO) -> dict[str, object]:
        """报告 cost 块（与经典回测同构；缺口径明确标注）。"""
        profiles = tuple(self._cost_model.profiles) if self._cost_model is not None else ()
        capital = Decimal(self._initial_capital)
        utilization = (
            (Decimal(self._margin_peak) / capital * Decimal("100")).quantize(Decimal("0.01"))
            if capital > ZERO
            else ZERO
        )
        return {
            "snapshot_hash": (
                cost_snapshot_hash(self._cost_model)
                if self._cost_model is not None
                else "NOT_APPLICABLE"
            ),
            "profile_versions": [
                {
                    "symbol": profile.symbol,
                    "version": profile.version,
                    "effective_from": profile.effective_from.isoformat(),
                    "source": profile.source.value,
                }
                for profile in profiles
            ],
            "commission_mode": profile_report_value(profiles, "commission_mode", enum=True),
            "broker_per_lot_fee": profile_report_value(profiles, "broker_per_lot_fee"),
            "commission_total": str(self._commission_total),
            "slippage_mode": (
                self._cost_model.slippage.mode.value if self._cost_model is not None else "NONE"
            ),
            "slippage_total": str(self._slippage_total),
            "roll_cost": str(roll_cost),
            "margin_peak": str(self._margin_peak),
            "margin_peak_utilization_pct": str(utilization),
            "margin_insufficient_rejects": self._margin_rejects,
            "comparable": bool(profiles)
            and all(profile.source is CostSource.BROKER_SETTLEMENT for profile in profiles),
        }

    # ------------------------------------------------------------------ 保护单
    def _register_protections(
        self, intent: IrIntent, fill_price: Decimal, bar: Bar
    ) -> None:
        """OPEN 成交后按成交价把 stop/take_profit 距离换算为绝对触发价。

        - ``stop`` 是距离（ATR/TICKS/PERCENT/FIXED），多头减、空头加；
        - ``take_profit`` 与 stop 同结构（另加 ``RR`` = 止损距离 × ratio），
          多头加、空头减；RR 依赖同一动作的 stop，stop 距离无效时拒绝；
        - 方向必须优于成交价，无效配置计入 ``rejected``，不改变开仓语义；
        - 无未来函数：ATR/PERCENT 只使用 ``signal_bar_close_ts`` 及之前的闭合 bar；
          PERCENT 止盈以成交价为基准（止损沿用信号收盘价）。
        """
        self._protections.pop(intent.symbol, None)
        if intent.stop is None and intent.take_profit is None:
            return
        instrument = self._instruments.get(intent.symbol)
        tick_size = Decimal(instrument.tick_size) if instrument is not None else Decimal("1")
        direction = intent.direction
        stop_price: Decimal | None = None
        stop_kind: str | None = None
        stop_distance = ZERO
        if isinstance(intent.stop, dict):
            stop_distance = self._stop_distance(
                intent.stop,
                intent.symbol,
                intent.signal_timeframe,
                intent.signal_bar_close_ts,
                intent.signal_bar_close,
                tick_size,
            )
            if stop_distance > ZERO:
                candidate = (
                    fill_price - stop_distance if direction == "LONG" else fill_price + stop_distance
                )
                if candidate > ZERO:
                    stop_price = candidate
                    stop_kind = str(intent.stop.get("kind") or "")
                    self._protection_stats["registered_stop"] += 1
        take_profit_price: Decimal | None = None
        take_profit_kind: str | None = None
        if isinstance(intent.take_profit, dict):
            tp_distance = self._take_profit_distance(
                intent.take_profit,
                stop_distance=stop_distance,
                fill_price=fill_price,
                symbol=intent.symbol,
                signal_tf=intent.signal_timeframe,
                event_ts=intent.signal_bar_close_ts,
                tick_size=tick_size,
            )
            candidate = ZERO
            if tp_distance > ZERO:
                candidate = (
                    fill_price + tp_distance if direction == "LONG" else fill_price - tp_distance
                )
            valid = candidate > ZERO and (
                (direction == "LONG" and candidate > fill_price)
                or (direction == "SHORT" and candidate < fill_price)
            )
            if valid:
                take_profit_price = candidate
                take_profit_kind = str(intent.take_profit.get("kind") or "")
                self._protection_stats["registered_take_profit"] += 1
            else:
                # 距离无效/方向不优于成交价的止盈会立即“触发”，按无效配置拒绝，
                # 不改变开仓语义；报告 rejected 计数可见。
                self._protection_stats["rejected"] += 1
        elif intent.take_profit is not None:
            # 运行时只接受与 stop 同结构对象；旧绝对价格在 validator 已 422。
            self._protection_stats["rejected"] += 1
        if stop_price is None and take_profit_price is None:
            return
        self._protections[intent.symbol] = IrProtection(
            rule_id=intent.rule_id,
            symbol=intent.symbol,
            contract=intent.contract,
            direction=direction,
            quantity=intent.quantity,
            intent_id=intent.intent_id,
            stop_price=stop_price,
            stop_kind=stop_kind,
            take_profit_price=take_profit_price,
            take_profit_kind=take_profit_kind,
        )
        self._emit(
            "PROTECTION_REGISTERED",
            ts=_bar_close_ts(bar),
            bar_close_ts=_bar_close_ts(bar),
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            intent=intent,
            payload={
                "fill_price": str(fill_price),
                "stop_price": str(stop_price) if stop_price is not None else None,
                "stop_kind": stop_kind,
                "take_profit_price": (
                    str(take_profit_price) if take_profit_price is not None else None
                ),
                "take_profit_kind": take_profit_kind,
            },
            reason="保护单注册",
        )

    def _check_protections(self, bar: Bar) -> None:
        """按执行 bar 的 high/low 触发保护单（止损优先于止盈）。"""
        protection = self._protections.get(bar.symbol)
        if protection is None:
            return
        ownership = self._ownership.get(bar.symbol)
        if ownership is None or ownership.rule_id != protection.rule_id:
            self._protections.pop(bar.symbol, None)
            return
        is_long = protection.direction == "LONG"
        price: Decimal | None = None
        kind: str | None = None
        if protection.stop_price is not None:
            if is_long and Decimal(bar.low) <= protection.stop_price:
                price = min(Decimal(bar.open), protection.stop_price)
                kind = "STOP_LOSS"
            elif not is_long and Decimal(bar.high) >= protection.stop_price:
                price = max(Decimal(bar.open), protection.stop_price)
                kind = "STOP_LOSS"
        if price is None and protection.take_profit_price is not None:
            if is_long and Decimal(bar.high) >= protection.take_profit_price:
                price = max(Decimal(bar.open), protection.take_profit_price)
                kind = "TAKE_PROFIT"
            elif not is_long and Decimal(bar.low) <= protection.take_profit_price:
                price = min(Decimal(bar.open), protection.take_profit_price)
                kind = "TAKE_PROFIT"
        if price is None or kind is None:
            return
        self._protections.pop(bar.symbol, None)
        intent = IrIntent(
            intent_id=f"protect-{protection.symbol}-{kind.lower()}-{bar.ts.strftime('%Y%m%d%H%M%S')}",
            intent_key=f"protect-{protection.intent_id}-{kind}-{bar.ts.isoformat()}",
            rule_id=protection.rule_id,
            symbol=protection.symbol,
            contract=protection.contract,
            action="CLOSE",
            direction=protection.direction,
            quantity=ownership.remaining_qty,
            signal_bar_close_ts=_bar_close_ts(bar),
            signal_bar_close=price,
            signal_timeframe=self._execution_tf,
            execution_timeframe=self._execution_tf,
            execution_open_ts=bar.ts,
            reason=kind,
            protection=kind,
        )
        instrument = self._instruments.get(protection.symbol)
        multiplier = Decimal(instrument.multiplier) if instrument is not None else Decimal("1")
        self._apply_close(intent, price, multiplier, bar, ownership)
        if kind == "STOP_LOSS":
            self._protection_stats["triggered_stop"] += 1
        else:
            self._protection_stats["triggered_take_profit"] += 1

    def _release_rule_pending_for_manual_close(
        self, symbol: str, rule_id: str, event_ts: datetime
    ) -> None:
        """手工平仓前精确处理本规则本品种的 PENDING intent（不静默 pop）。

        OPEN → ``CANCELLED``（``MANUAL_CLOSE``）；CLOSE → ``SUPERSEDED``
        （手工平仓已替代该平仓意图）。仅处理当前 pending 对象本身，避免误删
        同 ``(symbol, rule)`` 下已被替换的新 intent。
        """
        pending = self._pending.get((symbol, rule_id))
        if pending is None:
            return
        if pending.action == "OPEN":
            self._cancel(pending, "MANUAL_CLOSE", event_ts)
        elif pending.action == "CLOSE":
            self._supersede_rule_intent(
                symbol,
                rule_id,
                event_ts,
                superseded_by="manual_close",
                reason="手工平仓替代旧 CLOSE intent",
            )

    def _drop_pending(self, intent: IrIntent) -> None:
        """仅当当前 pending 仍是该 intent 时移除；防止旧 intent 误删新 intent。"""
        key = (intent.symbol, intent.rule_id)
        if self._pending.get(key) is intent:
            self._pending.pop(key, None)

    # ------------------------------------------------------------------ 信号评估
    def on_signal_bar(self, bar: Bar, rule_id: str) -> None:
        """``evaluate_on`` 周期闭合：求值条件/状态机并产生 intent。"""
        if bar.final is not True:
            return
        rule = self._rules.get(rule_id)
        if rule is None or not bool(rule.get("enabled", True)):
            return
        tf = _TF_BY_MINUTES.get(bar.interval_minutes)
        evaluate_on_value = rule.get("evaluate_on")
        evaluate_on = (
            [str(item) for item in evaluate_on_value]
            if isinstance(evaluate_on_value, list)
            else []
        )
        if tf is None or tf not in evaluate_on:
            return
        symbol = bar.symbol
        rule_symbols_value = rule.get("symbols")
        rule_symbols = (
            [str(item) for item in rule_symbols_value]
            if isinstance(rule_symbols_value, list)
            else self._symbols
        )
        if symbol not in rule_symbols:
            return
        close_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
        decided_key = (symbol, tf, rule_id)
        previous = self._decided.get(decided_key)
        if previous is not None and bar.ts <= previous:
            return
        self._decided[decided_key] = bar.ts
        self._decided_fingerprint[decided_key] = _fingerprint(bar)
        state = self._states.get(self._state_key(symbol, rule_id)) or self._new_state(rule, symbol, rule_id)
        state.last_bars[tf] = bar.ts
        state.last_evaluated_by_tf[tf] = bar.ts
        rule_params = self._rule_params.get(rule_id, {})
        result = self.evaluate_condition(
            rule["conditions"], symbol, close_ts, rule_params=rule_params  # type: ignore[arg-type]
        )
        self._record_lookahead(close_ts, symbol, rule_id, tf, result.used_bars)
        self._update_data_gap(state, symbol, rule_id, tf, close_ts, result.data_gap)
        previous_condition = state.last_condition
        state.last_condition = result.value
        if result.value == FALSE and previous_condition == TRUE:
            # INV-EX-05：同一评估周期的信号由 TRUE 转为 FALSE，旧 OPEN intent
            # 立即失效；CLOSE 必须保留（退出/减仓路径不受影响）。
            self._cancel_pending_open(
                symbol,
                rule_id,
                "SIGNAL_INVALIDATED",
                close_ts,
                timeframe=tf,
            )
        if result.value == TRUE and previous_condition != TRUE:
            self._emit(
                "CONDITION_TRUE",
                ts=close_ts,
                bar_close_ts=close_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=tf,
                payload={"condition": TRUE},
                reason=state.reason,
            )
        if result.value == UNKNOWN:
            return

        trade_taken = False
        machine = rule.get("state_machine")
        if isinstance(machine, dict):
            trade_taken = self._run_state_machine(
                machine, state, rule, symbol, bar, tf, close_ts, rule_params
            )
        if result.value == TRUE:
            actions = rule.get("actions") or []
            if isinstance(actions, list):
                trade_taken = self._execute_actions(
                    [dict(action) for action in actions],
                    state,
                    rule,
                    symbol,
                    bar,
                    tf,
                    close_ts,
                    trade_taken,
                )

    def _run_state_machine(
        self,
        machine: Mapping[str, object],
        state: _RuleState,
        rule: dict[str, object],
        symbol: str,
        bar: Bar,
        tf: str,
        event_ts: datetime,
        rule_params: Mapping[str, object],
    ) -> bool:
        states = machine.get("states")
        if not isinstance(states, dict):
            return False
        initial = str(machine.get("initial") or "") or FLAT_STATE
        current = state.machine_state or initial
        if current not in states:
            state.error_state = "ERROR"
            self._emit(
                "STATE_INVALID",
                ts=event_ts,
                bar_close_ts=event_ts,
                symbol=symbol,
                rule_id=str(rule["id"]),
                timeframe=tf,
                severity="ERROR",
                payload={"machine_state": current},
                reason="当前状态不在 IR 声明中",
            )
            return False
        transitions = states[current].get("on") if isinstance(states[current], dict) else None
        if not isinstance(transitions, list):
            return False
        trade_taken = False
        for transition in transitions:
            if not isinstance(transition, dict):
                continue
            condition = transition.get("when")
            if not isinstance(condition, dict):
                continue
            result = self.evaluate_condition(
                condition, symbol, event_ts, rule_params=rule_params
            )
            self._record_lookahead(
                event_ts, symbol, str(rule["id"]), tf, result.used_bars
            )
            if result.value != TRUE:
                continue
            target = str(transition.get("to") or "")
            previous = state.machine_state or initial
            state.machine_state = target
            self._emit(
                "STATE_TRANSITION",
                ts=event_ts,
                bar_close_ts=event_ts,
                symbol=symbol,
                rule_id=str(rule["id"]),
                timeframe=tf,
                payload={"from": previous, "to": target, "reason": state.reason},
                reason=state.reason,
            )
            actions = transition.get("actions") or []
            if isinstance(actions, list):
                trade_taken = self._execute_actions(
                    [dict(action) for action in actions],
                    state,
                    rule,
                    symbol,
                    bar,
                    tf,
                    event_ts,
                    trade_taken,
                )
            if target == FLAT_STATE:
                # INV-EX-05：进入 FLAT（运行态唯一空仓状态）时本规则本品种的
                # PENDING OPEN 立即取消；CLOSE 保留，避免退出路径无法减仓。
                self._cancel_pending_open(
                    symbol,
                    str(rule["id"]),
                    "STATE_EXIT",
                    event_ts,
                )
            break
        return trade_taken

    # ------------------------------------------------------------------ 条件求值
    def evaluate_condition(
        self,
        node: Mapping[str, object],
        symbol: str,
        event_ts: datetime,
        *,
        rule_params: Mapping[str, object] | None = None,
    ) -> ConditionResult:
        """公开的三值条件求值（单测真值表直接复用）。"""
        value, used, gap = self._eval_node(
            node, symbol, event_ts, rule_params or {}
        )
        return ConditionResult(value=value, used_bars=used, data_gap=gap)

    def _eval_node(
        self,
        node: Mapping[str, object],
        symbol: str,
        event_ts: datetime,
        rule_params: Mapping[str, object],
    ) -> tuple[str, list[tuple[str, datetime]], bool]:
        op = str(node.get("op") or "")
        if op in ("AND", "OR"):
            args = node.get("args")
            if not isinstance(args, list) or not args:
                return UNKNOWN, [], False
            used: list[tuple[str, datetime]] = []
            gap = False
            values: list[str] = []
            for arg in args:
                if not isinstance(arg, dict):
                    return UNKNOWN, used, gap
                value, child_used, child_gap = self._eval_node(
                    arg, symbol, event_ts, rule_params
                )
                values.append(value)
                used.extend(child_used)
                gap = gap or child_gap
            if op == "AND":
                if FALSE in values:
                    return FALSE, used, gap
                if UNKNOWN in values:
                    return UNKNOWN, used, gap
                return TRUE, used, gap
            if TRUE in values:
                return TRUE, used, gap
            if UNKNOWN in values:
                return UNKNOWN, used, gap
            return FALSE, used, gap
        if op == "NOT":
            arg = node.get("arg")
            if not isinstance(arg, dict):
                return UNKNOWN, [], False
            value, used, gap = self._eval_node(arg, symbol, event_ts, rule_params)
            if value == UNKNOWN:
                return UNKNOWN, used, gap
            return (FALSE if value == TRUE else TRUE), used, gap
        if op != "CMP":
            return UNKNOWN, [], False
        cmp_op = str(node.get("cmp") or "")
        left_node = node.get("left")
        right_node = node.get("right")
        if not isinstance(left_node, dict) or not isinstance(right_node, dict):
            return UNKNOWN, [], False
        need_prev = cmp_op in ("CROSS_OVER", "CROSS_UNDER")
        left, left_prev, left_used, left_missing = self._operand(
            left_node, symbol, event_ts, need_prev=need_prev, rule_params=rule_params
        )
        right, right_prev, right_used, right_missing = self._operand(
            right_node, symbol, event_ts, need_prev=need_prev, rule_params=rule_params
        )
        used = [*left_used, *right_used]
        gap = left_missing == "gap" or right_missing == "gap"
        if left_missing or right_missing:
            return UNKNOWN, used, gap
        if need_prev:
            if left_prev is None or right_prev is None:
                return UNKNOWN, used, gap
            if not all(isinstance(item, Decimal) for item in (left, right, left_prev, right_prev)):
                return UNKNOWN, used, gap
            assert isinstance(left, Decimal) and isinstance(right, Decimal)
            assert isinstance(left_prev, Decimal) and isinstance(right_prev, Decimal)
            if cmp_op == "CROSS_OVER":
                value = TRUE if left > right and left_prev <= right_prev else FALSE
            else:
                value = TRUE if left < right and left_prev >= right_prev else FALSE
            return value, used, gap
        return _compare(cmp_op, left, right), used, gap

    def _operand(
        self,
        operand: Mapping[str, object],
        symbol: str,
        event_ts: datetime,
        *,
        need_prev: bool,
        rule_params: Mapping[str, object],
    ) -> tuple[Decimal | str, Decimal | str | None, list[tuple[str, datetime]], str | None]:
        kind = str(operand.get("kind") or "")
        used: list[tuple[str, datetime]] = []
        previous: Decimal | None = None
        if kind == "BAR_FIELD":
            tf = str(operand.get("tf") or "")
            field_name = str(operand.get("field") or "")
            offset = _as_int(operand.get("offset"))
            current, missing = self._bar_field(symbol, tf, field_name, event_ts, offset, used)
            if need_prev and missing is None:
                previous, _ = self._bar_field(
                    symbol, tf, field_name, event_ts, offset + 1, used
                )
            if current is None:
                return ZERO, None, used, missing or "insufficient"
            return current, previous, used, missing
        if kind == "INDICATOR":
            tf = str(operand.get("tf") or "")
            name = str(operand.get("name") or "")
            params = operand.get("params") or {}
            offset = _as_int(operand.get("offset"))
            if not isinstance(params, dict):
                return ZERO, None, [], "insufficient"
            series = self._series.get(
                self._series_key(symbol, tf, name, {str(k): v for k, v in params.items()})
            )
            if series is None:
                return ZERO, None, [], "insufficient"
            current, close_ts = series.value_at(event_ts, offset)
            if close_ts is not None:
                used.append((tf, close_ts))
            missing = None
            if current is None:
                missing = "insufficient"
            elif self._stale(tf, event_ts, series.latest_close_ts(event_ts)):
                missing = "gap"
            if need_prev and missing is None:
                previous, prev_close_ts = series.value_at(event_ts, offset + 1)
                if prev_close_ts is not None:
                    used.append((tf, prev_close_ts))
                if previous is None:
                    missing = "insufficient"
            if current is None:
                return ZERO, previous, used, missing
            return current, previous, used, missing
        if kind == "VOLUME_RATIO":
            tf = str(operand.get("tf") or "")
            period = _as_int(operand.get("period"))
            series = self._series.get(self._series_key(symbol, tf, "volume_ma", {"period": period}))
            if series is None:
                return ZERO, None, [], "insufficient"
            bar, missing = self._latest_bar(symbol, tf, event_ts, 0)
            current = None
            if bar is not None:
                used.append((tf, bar.ts + timedelta(minutes=timeframe_minutes(tf))))
                ma, ma_close_ts = series.value_at(event_ts, 0)
                if ma_close_ts is not None:
                    used.append((tf, ma_close_ts))
                if ma is not None and ma > ZERO:
                    current = Decimal(bar.volume) / ma
                else:
                    missing = "insufficient"
            elif missing is None:
                missing = "insufficient"
            if need_prev and missing is None:
                prev_bar, _ = self._latest_bar(symbol, tf, event_ts, 1)
                prev_ma, prev_ma_ts = series.value_at(event_ts, 1)
                if prev_bar is not None and prev_ma is not None and prev_ma > ZERO:
                    previous = Decimal(prev_bar.volume) / prev_ma
                    used.append((tf, prev_bar.ts + timedelta(minutes=timeframe_minutes(tf))))
                    if prev_ma_ts is not None:
                        used.append((tf, prev_ma_ts))
                else:
                    missing = "insufficient"
            if current is None:
                return ZERO, previous, used, missing
            return current, previous, used, missing
        if kind == "CONST":
            parsed = as_decimal(operand.get("value"))
            if parsed is None:
                return ZERO, None, [], "insufficient"
            return parsed, parsed, [], None
        if kind == "PARAM":
            name = str(operand.get("name") or "")
            value = rule_params.get(name)
            if value is None:
                value = self._top_params.get(name)
            if value is None:
                field_schema = self._params_schema.get(name)
                value = field_schema.get("default") if field_schema else None
            if value is None:
                return ZERO, None, [], "insufficient"
            parsed = as_decimal(value)
            if parsed is not None:
                return parsed, parsed, [], None
            return str(value), str(value), [], None
        if kind == "POSITION":
            field_name = str(operand.get("field") or "")
            value = self._position_value(symbol, field_name)
            return value, value, [], None
        return ZERO, None, [], "insufficient"

    def _bar_field(
        self,
        symbol: str,
        tf: str,
        field_name: str,
        event_ts: datetime,
        offset: int,
        used: list[tuple[str, datetime]],
    ) -> tuple[Decimal | None, str | None]:
        bar, missing = self._latest_bar(symbol, tf, event_ts, offset)
        if bar is None:
            return None, missing or "insufficient"
        used.append((tf, bar.ts + timedelta(minutes=timeframe_minutes(tf))))
        value = getattr(bar, field_name, None)
        if value is None:
            return None, "insufficient"
        return Decimal(value), None

    def _latest_bar(
        self, symbol: str, tf: str, event_ts: datetime, offset: int
    ) -> tuple[Bar | None, str | None]:
        bars = self._closed.get((symbol, tf))
        if not bars:
            return None, "insufficient"
        timestamps = self._closed_ts[(symbol, tf)]
        pos = bisect_right(timestamps, event_ts)
        index = pos - 1 - offset
        if index < 0:
            return None, "insufficient"
        if offset == 0 and self._stale(tf, event_ts, timestamps[index]):
            return None, "gap"
        return bars[index], None

    def _stale(
        self, tf: str, event_ts: datetime, close_ts: datetime | None
    ) -> bool:
        if close_ts is None:
            return True
        gap = timedelta(minutes=STALE_GAP_MULTIPLIER * timeframe_minutes(tf))
        return event_ts - close_ts > gap

    def _position_value(self, symbol: str, field_name: str) -> Decimal | str:
        ownership = self._ownership.get(symbol)
        if field_name == "ownership_rule":
            return ownership.rule_id if ownership is not None else ""
        if field_name == "quantity":
            return ownership.remaining_qty if ownership is not None else ZERO
        if field_name == "net_direction":
            if ownership is None:
                return ZERO
            return Decimal("1") if ownership.direction == "LONG" else Decimal("-1")
        if field_name == "unrealized_pct":
            if ownership is None:
                return ZERO
            position = self._positions.get(ownership.contract)
            price = self._last_prices.get(symbol)
            if position is None or price is None or position.avg_price == ZERO:
                return ZERO
            diff = price - position.avg_price
            if position.direction is Direction.SHORT:
                diff = -diff
            return diff / position.avg_price * Decimal("100")
        return ZERO

    def _record_lookahead(
        self,
        event_ts: datetime,
        symbol: str,
        rule_id: str,
        timeframe: str,
        used_bars: Sequence[tuple[str, datetime]],
    ) -> None:
        self._lookahead_checks += len(used_bars)
        for tf, close_ts in used_bars:
            if close_ts <= event_ts:
                continue
            violation = {
                "symbol": symbol,
                "rule_id": rule_id,
                "timeframe": tf,
                "event_ts": event_ts,
                "bar_close_ts": close_ts,
                "evaluated_timeframe": timeframe,
            }
            if len(self._lookahead_violations) < MAX_LOOKAHEAD_VIOLATIONS:
                self._lookahead_violations.append(violation)
            if self._lookahead_enabled:
                raise LookaheadViolation(
                    f"读取未来 bar：{symbol} {tf} close_ts={close_ts.isoformat()} > "
                    f"event_ts={event_ts.isoformat()}",
                    violations=self._lookahead_violations,
                )

    # ------------------------------------------------------------------ 动作
    def _execute_actions(
        self,
        actions: list[dict[str, object]],
        state: _RuleState,
        rule: dict[str, object],
        symbol: str,
        bar: Bar,
        tf: str,
        event_ts: datetime,
        trade_taken: bool,
    ) -> bool:
        rule_id = str(rule["id"])
        for action in actions:
            action_type = str(action.get("type") or "")
            if action_type == "SET_PHASE":
                state.phase = str(action.get("value") or "")
                self._emit(
                    "PHASE_CHANGED",
                    ts=event_ts,
                    bar_close_ts=event_ts,
                    symbol=symbol,
                    rule_id=rule_id,
                    timeframe=tf,
                    payload={"phase": state.phase},
                    reason=state.reason,
                )
                continue
            if action_type == "SET_REASON":
                state.reason = str(action.get("value") or "")
                self._emit(
                    "PHASE_CHANGED",
                    ts=event_ts,
                    bar_close_ts=event_ts,
                    symbol=symbol,
                    rule_id=rule_id,
                    timeframe=tf,
                    payload={"phase": state.phase, "reason": state.reason, "change": "reason"},
                    reason=state.reason,
                )
                continue
            if action_type == "NOOP":
                continue
            if action_type in ("OPEN", "CLOSE", "CANCEL"):
                if trade_taken:
                    continue
                trade_taken = self._execute_trade_action(
                    action, state, rule, symbol, bar, tf, event_ts
                )
        return trade_taken

    def _execute_trade_action(
        self,
        action: dict[str, object],
        state: _RuleState,
        rule: dict[str, object],
        symbol: str,
        bar: Bar,
        tf: str,
        event_ts: datetime,
    ) -> bool:
        rule_id = str(rule["id"])
        action_type = str(action["type"])
        if action_type == "CANCEL":
            pending = self._pending.get((symbol, rule_id))
            if pending is not None:
                self._cancel(pending, "ACTION_CANCEL", event_ts)
            return True
        if action_type == "CLOSE":
            ownership = self._ownership.get(symbol)
            if ownership is None or ownership.rule_id != rule_id:
                return True
            if self._cooldown_blocked(state, rule, symbol, "CLOSE"):
                return True
            self._supersede_rule_intent(symbol, rule_id, event_ts)
            self._create_intent(
                action="CLOSE",
                direction=ownership.direction,
                quantity=ownership.remaining_qty,
                symbol=symbol,
                rule_id=rule_id,
                bar=bar,
                tf=tf,
                event_ts=event_ts,
                reason=state.reason,
                contract=ownership.contract,
            )
            return True
        # OPEN
        if state.data_gap:
            self._emit(
                "INTENT_REJECTED",
                ts=event_ts,
                bar_close_ts=event_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=tf,
                severity="WARNING",
                payload={"action": "OPEN", "error_code": "DATA_GAP"},
                reason="数据缺口禁止开仓",
            )
            return True
        ownership = self._ownership.get(symbol)
        if ownership is not None:
            self._emit(
                "POSITION_HELD_BLOCKED",
                ts=event_ts,
                bar_close_ts=event_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=tf,
                payload={
                    "owner_rule": ownership.rule_id,
                    "remaining_qty": str(ownership.remaining_qty),
                },
                reason="同品种已有活动归属，stack=false 不允许加仓/接管",
            )
            return True
        for (pending_symbol, _pending_rule), pending in self._pending.items():
            if pending_symbol == symbol and pending.action == "OPEN":
                self._emit(
                    "POSITION_HELD_BLOCKED",
                    ts=event_ts,
                    bar_close_ts=event_ts,
                    symbol=symbol,
                    rule_id=rule_id,
                    timeframe=tf,
                    payload={"pending_rule": pending.rule_id},
                    reason="同品种已有活动 OPEN intent",
                )
                return True
        if self._cooldown_blocked(state, rule, symbol, "OPEN"):
            return True
        quantity = self._open_quantity(action, symbol, bar, tf, event_ts)
        if quantity <= ZERO:
            self._emit(
                "INTENT_REJECTED",
                ts=event_ts,
                bar_close_ts=event_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=tf,
                severity="WARNING",
                payload={"action": "OPEN", "error_code": "POSITION_SIZE_ZERO"},
                reason="风险预算不足，无法计算开仓手数",
            )
            return True
        self._supersede_rule_intent(symbol, rule_id, event_ts)
        direction = str(action.get("direction") or "LONG")
        stop = action.get("stop")
        take_profit = action.get("take_profit")
        self._create_intent(
            action="OPEN",
            direction=direction,
            quantity=quantity,
            symbol=symbol,
            rule_id=rule_id,
            bar=bar,
            tf=tf,
            event_ts=event_ts,
            reason=state.reason,
            stop=dict(stop) if isinstance(stop, dict) else None,
            take_profit=dict(take_profit) if isinstance(take_profit, dict) else None,
        )
        return True

    def _cooldown_blocked(
        self,
        state: _RuleState,
        rule: dict[str, object],
        symbol: str,
        action: str,
    ) -> bool:
        cooldown = rule.get("cooldown")
        if not isinstance(cooldown, dict):
            return False
        scope = str(cooldown.get("scope") or "entry")
        index = self._exec_bar_index.get(symbol, 0)
        if action == "OPEN" and scope in ("entry", "all"):
            limit = _as_int(cooldown.get("after_open_bars"))
            last = state.cooldown.get("last_open_index")
            return limit > 0 and last is not None and index - last <= limit
        if action == "CLOSE" and scope in ("exit", "all"):
            limit = _as_int(cooldown.get("after_close_bars"))
            last = state.cooldown.get("last_close_index")
            return limit > 0 and last is not None and index - last <= limit
        return False

    def _open_quantity(
        self,
        action: dict[str, object],
        symbol: str,
        bar: Bar,
        tf: str,
        event_ts: datetime,
    ) -> Decimal:
        lots = action.get("lots")
        if isinstance(lots, int) and not isinstance(lots, bool):
            return Decimal(_as_int(lots))
        instrument = self._instruments.get(symbol)
        multiplier = Decimal(instrument.multiplier) if instrument is not None else Decimal("1")
        tick_size = Decimal(instrument.tick_size) if instrument is not None else Decimal("1")
        price = Decimal(bar.close)
        stop = action.get("stop")
        if isinstance(stop, dict):
            distance = self._stop_distance(stop, symbol, tf, event_ts, price, tick_size)
        else:
            distance = self._default_stop_distance(symbol, tf, event_ts, price)
        per_lot_risk = distance * multiplier
        if per_lot_risk <= ZERO:
            return Decimal("1")
        budget = self.equity() * self._risk_per_trade_pct
        lots_value = int((budget / per_lot_risk).to_integral_value(rounding=ROUND_FLOOR))
        return Decimal(max(1, lots_value))

    def _stop_distance(
        self,
        stop: Mapping[str, object],
        symbol: str,
        signal_tf: str,
        event_ts: datetime,
        price: Decimal,
        tick_size: Decimal,
    ) -> Decimal:
        kind = str(stop.get("kind") or "")
        if kind == "ATR":
            tf = str(stop.get("tf") or signal_tf)
            period = _as_int(stop.get("period"), 14)
            atr = self._atr_value(symbol, tf, period, event_ts)
            return atr * Decimal(str(stop.get("mult") or 1))
        value = Decimal(str(stop.get("value") or 1))
        if kind == "TICKS":
            return value * tick_size
        if kind == "PERCENT":
            return price * value / Decimal("100")
        return value

    def _take_profit_distance(
        self,
        take_profit: Mapping[str, object],
        *,
        stop_distance: Decimal,
        fill_price: Decimal,
        symbol: str,
        signal_tf: str,
        event_ts: datetime,
        tick_size: Decimal,
    ) -> Decimal:
        """止盈距离：RR = 止损距离 × ratio，其余与 stop 同口径。

        PERCENT 以**成交价**为基准（止盈从实际开仓价起算）；RR 依赖同一动作的
        stop，stop 距离无效（数据不足/未注册）时返回 0，由调用方计入 rejected。
        """
        kind = str(take_profit.get("kind") or "")
        if kind == "RR":
            ratio = as_decimal(take_profit.get("mult"))
            if ratio is None or ratio <= ZERO or stop_distance <= ZERO:
                return ZERO
            return stop_distance * ratio
        if kind in STOP_KINDS:
            return self._stop_distance(
                take_profit, symbol, signal_tf, event_ts, fill_price, tick_size
            )
        return ZERO

    def _default_stop_distance(
        self, symbol: str, tf: str, event_ts: datetime, price: Decimal
    ) -> Decimal:
        atr = self._atr_value(symbol, tf, 14, event_ts)
        return atr if atr > ZERO else price * Decimal("0.01")

    def _atr_value(
        self, symbol: str, tf: str, period: int, event_ts: datetime
    ) -> Decimal:
        """按 Wilder ATR 计算最近闭合值（开仓动作很少，直接按缓存计算）。"""
        bars = self._closed.get((symbol, tf))
        if not bars:
            return ZERO
        timestamps = self._closed_ts[(symbol, tf)]
        pos = bisect_right(timestamps, event_ts)
        window = bars[max(0, pos - period - 1) : pos]
        if len(window) < 2:
            return ZERO
        trs: list[Decimal] = []
        for previous, current in zip(window, window[1:], strict=False):
            high = Decimal(current.high)
            low = Decimal(current.low)
            prev_close = Decimal(previous.close)
            # sizing/止损距离必须是真实点数：adj bar（ratio 复权）的 TR 按当根
            # bar 的 adj_factor 折算回 raw（跨换月边界的 TR 天然处于新段尺度，
            # 除以当根因子同样成立；真实价/difference 因子恒 1，逐位不变）。
            trs.append(
                max(
                    high - low,
                    abs(high - prev_close),
                    abs(low - prev_close),
                )
                / Decimal(current.adj_factor)
            )
        if not trs:
            return ZERO
        return sum(trs, ZERO) / Decimal(len(trs))

    def _create_intent(
        self,
        *,
        action: str,
        direction: str,
        quantity: Decimal,
        symbol: str,
        rule_id: str,
        bar: Bar,
        tf: str,
        event_ts: datetime,
        reason: str | None,
        stop: dict[str, object] | None = None,
        take_profit: dict[str, object] | None = None,
        contract: str | None = None,
    ) -> None:
        """创建 PENDING intent。

        ``contract`` 显式指定报单合约（换月后 CLOSE 必须平 ownership 所在
        合约，不能跟随新主力信号 bar，否则会把旧仓归属消耗到新合约上）；
        缺省沿用信号 bar 合约，回测虚拟主力仍落 ``{symbol}9999``。
        """
        execution_open_ts = self._next_execution_open(symbol, event_ts, tf)
        # 无下一根执行 bar 时仍创建 intent 以保留完整生命周期；用信号 close 作
        # 占位（不参与撮合），并立即 CANCELLED。
        stored_open_ts = execution_open_ts if execution_open_ts is not None else event_ts
        intent_key = _intent_key(
            self.instance_id, rule_id, symbol, action, direction, event_ts
        )
        intent = IrIntent(
            intent_id=f"intent-{intent_key[:16]}",
            intent_key=intent_key,
            rule_id=rule_id,
            symbol=symbol,
            contract=contract or bar.contract or f"{symbol}9999",
            action=action,
            direction=direction,
            quantity=quantity,
            signal_bar_close_ts=event_ts,
            signal_bar_close=Decimal(bar.close),
            signal_timeframe=tf,
            execution_timeframe=self._execution_tf,
            execution_open_ts=stored_open_ts,
            reason=reason,
            stop=dict(stop) if isinstance(stop, dict) else None,
            take_profit=take_profit,
            bar_source=self._bar_sources.get((symbol, tf, bar.ts)),
        )
        self._pending[(symbol, rule_id)] = intent
        self._emit(
            "ACTION_INTENT_CREATED",
            ts=event_ts,
            bar_close_ts=event_ts,
            symbol=symbol,
            rule_id=rule_id,
            timeframe=tf,
            intent=intent,
            payload={
                "action": action,
                "direction": direction,
                "quantity": str(quantity),
                "intent_key": intent_key,
                "execution_open_ts": execution_open_ts,
                "execution_timeframe": self._execution_tf,
                "execution_mode": "next_open",
                **(
                    {"protective_order": True}
                    if intent.stop is not None or intent.take_profit is not None
                    else {}
                ),
            },
            reason=reason,
        )
        # 缺 bar：按实际执行 bar 序列找不到下一根即取消（INV-EX-02：不追价、
        # 不静默顺延到第二根）。
        if execution_open_ts is None:
            self._cancel(intent, "EXECUTION_BAR_MISSING", event_ts)

    def _next_execution_open(
        self,
        symbol: str,
        signal_close_ts: datetime,
        signal_timeframe: str | None = None,
    ) -> datetime | None:
        """信号之后紧邻的执行 bar 开盘时刻（按实际 bar 序列，不做分钟整除）。

        必须使用真实执行 bar 的 ``ts`` 序列找最近一根：分钟整除会在午休、
        夜盘、节假日、不连续交易时段产生不存在的开盘时刻，从而误判为
        “缺 bar”或错误顺延。

        C5 P0：1m→1m 时信号 bar 收盘 ``bar.ts+1m`` 就是紧邻下一根执行
        bar 的开盘，必须用 ``>=``；严格 ``>`` 会跳一根到 ``bar.ts+2m``。
        跨周期（15m→1m）与 3m→3m 保持原严格 ``>`` 口径，避免改变既有
        回测/实盘执行时点。找不到下一根返回 ``None``。
        """
        opens = self._exec_open_ts.get(symbol) or []
        immediate_next_bar = signal_timeframe == self._execution_tf == "1m"
        index = (
            bisect_left(opens, signal_close_ts)
            if immediate_next_bar
            else bisect_right(opens, signal_close_ts)
        )
        if index >= len(opens):
            return None
        return opens[index]

    def _supersede_rule_intent(
        self,
        symbol: str,
        rule_id: str,
        event_ts: datetime,
        *,
        superseded_by: str = "new_intent",
        reason: str = "反向/新信号取代旧 intent",
    ) -> None:
        pending = self._pending.get((symbol, rule_id))
        if pending is None:
            return
        pending.status = "SUPERSEDED"
        self._drop_pending(pending)
        self._emit(
            "INTENT_SUPERSEDED",
            ts=event_ts,
            bar_close_ts=event_ts,
            symbol=symbol,
            rule_id=rule_id,
            timeframe=pending.signal_timeframe,
            intent=pending,
            payload={"action": pending.action, "superseded_by": superseded_by},
            reason=reason,
        )

    def _cancel_pending_open(
        self,
        symbol: str,
        rule_id: str,
        reason: str,
        event_ts: datetime,
        *,
        timeframe: str | None = None,
    ) -> None:
        """取消本 ``(symbol, rule)`` 的 PENDING OPEN intent（CLOSE 保留）。

        状态机退出/信号失效/数据缺口只让开仓意图失效；已持仓的平仓意图必须
        继续执行（INV-EX-05、设计 §6.3）。``timeframe`` 用于限定同一评估周期
        的信号失效，避免跨周期评估误取消。
        """
        intent = self._pending.get((symbol, rule_id))
        if intent is None or intent.action != "OPEN":
            return
        if timeframe is not None and intent.signal_timeframe != timeframe:
            return
        self._cancel(intent, reason, event_ts)

    def _cancel(self, intent: IrIntent, reason: str, event_ts: datetime) -> None:
        if intent.status != "PENDING":
            return
        intent.status = "CANCELLED"
        self._drop_pending(intent)
        self._cancelled_reasons[reason] = self._cancelled_reasons.get(reason, 0) + 1
        self._emit(
            "INTENT_CANCELLED",
            ts=event_ts,
            bar_close_ts=event_ts,
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            intent=intent,
            severity="WARNING",
            payload={
                "action": intent.action,
                "cancel_reason": reason,
                "execution_open_ts": intent.execution_open_ts,
            },
            reason=reason,
        )

    def finalize(self) -> None:
        """回测结束：所有未到执行窗口的 intent 一律取消（不跨 bar 保留）。"""
        for intent in list(self._pending.values()):
            self._cancel(intent, "EXECUTION_BAR_MISSING", intent.execution_open_ts)

    # ------------------------------------------------------------------ 状态/事件
    def _update_data_gap(
        self,
        state: _RuleState,
        symbol: str,
        rule_id: str,
        tf: str,
        event_ts: datetime,
        gap: bool,
    ) -> None:
        if gap and not state.data_gap:
            state.data_gap = True
            state.error_state = "DATA_GAP"
            self._emit(
                "DATA_GAP",
                ts=event_ts,
                bar_close_ts=event_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=tf,
                severity="WARNING",
                payload={"error_state": "DATA_GAP"},
                reason="最近闭合 bar 超过 stale_gap，条件返回 UNKNOWN",
            )
            # INV-EX-05：数据缺口转为 True 时取消本 (symbol, rule) 的 PENDING
            # OPEN；恢复后重新评估，旧 intent 不复活，CLOSE 保留。
            self._cancel_pending_open(
                symbol, rule_id, "DATA_GAP", event_ts
            )
        elif not gap and state.data_gap:
            state.data_gap = False
            state.error_state = "NORMAL"
            self._emit(
                "DATA_GAP_RECOVERED",
                ts=event_ts,
                bar_close_ts=event_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=tf,
                payload={"error_state": "NORMAL"},
                reason="数据缺口恢复",
            )

    def _emit(
        self,
        event_type: str,
        *,
        ts: datetime,
        bar_close_ts: datetime | None = None,
        symbol: str | None = None,
        rule_id: str | None = None,
        timeframe: str | None = None,
        severity: str = "INFO",
        payload: dict[str, object] | None = None,
        reason: str | None = None,
        intent: IrIntent | None = None,
    ) -> None:
        self._seq += 1
        state = self._states.get(self._state_key(symbol, rule_id)) if symbol and rule_id else None
        self._events.append(
            IrEvent(
                seq=self._seq,
                event_type=event_type,
                severity=severity,
                ts=ts,
                bar_close_ts=bar_close_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=timeframe,
                machine_state=state.machine_state if state is not None else None,
                phase=state.phase if state is not None else None,
                intent_id=intent.intent_id if intent is not None else None,
                intent_status=intent.status if intent is not None else None,
                payload=dict(payload or {}),
                reason=reason,
            )
        )
        self._last_event_ts = ts

    # ------------------------------------------------------------------ 内部工具
    def _state_key(self, symbol: str, rule_id: str) -> tuple[str, str]:
        return symbol, rule_id

    def _new_state(
        self, rule: dict[str, object], symbol: str, rule_id: str
    ) -> _RuleState:
        machine = rule.get("state_machine")
        initial: str | None = None
        if isinstance(machine, dict):
            # 运行态空仓唯一为 FLAT；validator 已强制 initial=FLAT。
            initial = str(machine.get("initial") or "") or FLAT_STATE
        state = _RuleState(machine_state=initial)
        self._states[self._state_key(symbol, rule_id)] = state
        return state

    def _resolve_params(self, rule: dict[str, object]) -> dict[str, object]:
        resolved: dict[str, object] = {
            name: field_schema["default"]
            for name, field_schema in self._params_schema.items()
            if "default" in field_schema
        }
        resolved.update(self._top_params)
        rule_params = rule.get("params")
        if isinstance(rule_params, dict):
            resolved.update(rule_params)
        return resolved

    def _collect_indicator_specs(
        self,
    ) -> dict[tuple[str, str], list[tuple[str, dict[str, object]]]]:
        buckets: dict[tuple[str, str], dict[str, tuple[str, dict[str, object]]]] = {}
        for rule in self._rules.values():
            symbols = rule.get("symbols") or self._symbols
            trees: list[dict[str, object]] = []
            conditions = rule.get("conditions")
            if isinstance(conditions, dict):
                trees.append(conditions)
            machine = rule.get("state_machine")
            if isinstance(machine, dict):
                states = machine.get("states")
                if isinstance(states, dict):
                    for state in states.values():
                        if not isinstance(state, dict):
                            continue
                        transitions = state.get("on")
                        if not isinstance(transitions, list):
                            continue
                        for transition in transitions:
                            if isinstance(transition, dict) and isinstance(
                                transition.get("when"), dict
                            ):
                                trees.append(transition["when"])  # type: ignore[arg-type]
            refs: list[tuple[str, str, dict[str, object]]] = []
            for tree in trees:
                refs.extend(_indicator_refs(tree))
            for symbol in [str(item) for item in symbols] if isinstance(symbols, list) else self._symbols:
                for tf, name, params in refs:
                    bucket = buckets.setdefault((str(symbol), tf), {})
                    key = f"{name}:{json.dumps(params, sort_keys=True, default=str)}"
                    bucket.setdefault(key, (name, dict(params)))
        return {key: list(value.values()) for key, value in buckets.items()}

    @staticmethod
    def _series_key(
        symbol: str, tf: str, name: str, params: Mapping[str, object]
    ) -> tuple[str, str, str]:
        return symbol, tf, f"{name}:{json.dumps(dict(params), sort_keys=True, default=str)}"


# ---------------------------------------------------------------------- 纯函数
def _comparable_ts(ts: datetime) -> datetime:
    """统一到同一基准比较时间戳（只去 tzinfo，不做时区换算，AGENTS #1）。"""
    return ts.replace(tzinfo=None)


def _bar_close_ts(bar: Bar) -> datetime:
    """bar 的事件时间：``ts + interval``（INV-RT-01）。"""
    return bar.ts + timedelta(minutes=bar.interval_minutes)


def _as_int(value: object, default: int = 0) -> int:
    """契约中的整数参数 → int；非法/布尔按默认值处理（不静默改语义）。"""
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _fingerprint(bar: Bar) -> tuple[object, ...]:
    return (
        bar.ts,
        Decimal(bar.open),
        Decimal(bar.high),
        Decimal(bar.low),
        Decimal(bar.close),
        Decimal(bar.volume),
        bar.contract,
    )


def _intent_key(
    instance_id: str,
    rule_id: str,
    symbol: str,
    action: str,
    direction: str,
    signal_bar_close_ts: datetime,
) -> str:
    """确定性幂等键（INV-EX-04）；重复创建命中同一 intent。"""
    import hashlib

    payload = "|".join(
        [
            instance_id,
            rule_id,
            symbol,
            action,
            direction,
            signal_bar_close_ts.isoformat(),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _compare(cmp_op: str, left: Decimal | str, right: Decimal | str) -> str:
    if isinstance(left, str) or isinstance(right, str):
        if cmp_op == "EQ":
            return TRUE if left == right else FALSE
        if cmp_op == "NE":
            return TRUE if left != right else FALSE
        return UNKNOWN
    if cmp_op == "GT":
        return TRUE if left > right else FALSE
    if cmp_op == "GTE":
        return TRUE if left >= right else FALSE
    if cmp_op == "LT":
        return TRUE if left < right else FALSE
    if cmp_op == "LTE":
        return TRUE if left <= right else FALSE
    if cmp_op == "EQ":
        return TRUE if left == right else FALSE
    if cmp_op == "NE":
        return TRUE if left != right else FALSE
    return UNKNOWN


def _indicator_refs(node: Mapping[str, object]) -> list[tuple[str, str, dict[str, object]]]:
    op = node.get("op")
    refs: list[tuple[str, str, dict[str, object]]] = []
    if op in ("AND", "OR"):
        args = node.get("args")
        if isinstance(args, list):
            for arg in args:
                if isinstance(arg, dict):
                    refs.extend(_indicator_refs(arg))
        return refs
    if op == "NOT":
        arg = node.get("arg")
        if isinstance(arg, dict):
            refs.extend(_indicator_refs(arg))
        return refs
    if op != "CMP":
        return refs
    for key in ("left", "right"):
        operand = node.get(key)
        if not isinstance(operand, dict):
            continue
        kind = str(operand.get("kind") or "")
        tf = str(operand.get("tf") or "")
        if kind == "INDICATOR":
            params = operand.get("params")
            refs.append(
                (
                    tf,
                    str(operand.get("name") or ""),
                    dict(params) if isinstance(params, dict) else {},
                )
            )
        elif kind == "VOLUME_RATIO":
            refs.append((tf, "volume_ma", {"period": _as_int(operand.get("period"))}))
    return refs


__all__ = [
    "ConditionResult",
    "FALSE",
    "IrEvent",
    "IrIntent",
    "IrOwnership",
    "IrRuntime",
    "LookaheadViolation",
    "PHASE_EXECUTION",
    "PHASE_PERSIST",
    "PHASE_PROTECTION",
    "PHASE_ROLL",
    "PHASE_SIGNAL",
    "TRUE",
    "UNKNOWN",
]
