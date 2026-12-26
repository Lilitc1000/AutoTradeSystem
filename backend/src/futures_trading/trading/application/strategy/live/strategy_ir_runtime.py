"""Strategy IR v1 回测运行时（内存实现，与实盘共用事件/评估/ownership 语义）。

本模块实现**回测部分**，不访问 DB/Redis/网络：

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

from collections import OrderedDict
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal

from futures_trading.common.cost_contract import CloseBucket, CostSource
from futures_trading.common.instrument import Instrument
from futures_trading.common.order_contract import Direction, Offset

from .....common.errors import ValidationError
from .....common.market_data_dto import Bar
from .....common.trading_calendar import trading_day_of
from .....common.types import ZERO, Price, Quantity
from ....domain.roll_policy import RollPolicy
from ....domain.service.cost_model import CostModel, cost_snapshot_hash, profile_report_value
from ....domain.strategy_contract import timeframe_minutes
from ...roll import RollEvent
from .strategy_ir_actions import IrActionsMixin
from .strategy_ir_config import IrConfigMixin
from .strategy_ir_eval import IrEvalMixin
from .strategy_ir_fills import IrFillsMixin
from .strategy_ir_helpers import (
    _bar_close_ts,
    _fingerprint,
)
from .strategy_ir_protection import IrProtectionMixin
from .strategy_ir_roll import IrRollMixin
from .strategy_ir_signal import _TF_BY_MINUTES, IrSignalMixin
from .strategy_ir_types import (
    IrEvent,
    IrIntent,
    IrOwnership,
    IrProtection,
    _IndicatorSeries,
    _Position,
    _RuleState,
)

# 已登记 bar 来源的保留上限（够覆盖一次重连重放窗口）
_MAX_BAR_SOURCES = 4096


class IrRuntime(
    IrProtectionMixin,
    IrSignalMixin,
    IrConfigMixin,
    IrEvalMixin,
    IrActionsMixin,
    IrRollMixin,
    IrFillsMixin,
):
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
        if not isinstance(timeframes, dict) or not isinstance(timeframes.get("evaluation"), list):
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
            None if position_cap_per_symbol is None else Quantity(Decimal(position_cap_per_symbol))
        )

        # 参数解析顺序：规则 params > 顶层 params > schema.default（INV-IR-09）。
        schema_value = ir.get("params_schema")
        self._params_schema: dict[str, dict[str, object]] = {
            str(name): dict(field)
            for name, field in (schema_value.items() if isinstance(schema_value, dict) else ())
            if isinstance(field, dict)
        }
        params_value = ir.get("params")
        self._top_params: dict[str, object] = dict(params_value) if isinstance(params_value, dict) else {}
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
            symbol: {ts + timedelta(minutes=self._exec_minutes) for ts in by_ts}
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
        self._bar_sources: OrderedDict[tuple[str, str, datetime], str] = OrderedDict()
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

    # ------------------------------------------------------------------ 成本（A2）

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
        self._margin_peak = max(self._margin_peak, self._occupied_margin(trading_day_of(bar.ts)))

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

    def _margin_available(self, intent: IrIntent, price: Decimal, multiplier: Decimal, bar: Bar) -> bool:
        """开仓前可用保证金校验（INV-COST-9）；不足拒绝并计数，不静默缩量。"""
        if self._cost_model is None:
            raise ValidationError("IR 回测必须注入 CostModel（成本口径不能静默回退）")
        trade_date = self._trading_date(bar.ts)
        required = Decimal(
            self._cost_model.margin_required(price, intent.quantity, multiplier, trade_date, symbol=intent.symbol)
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
                cost_snapshot_hash(self._cost_model) if self._cost_model is not None else "NOT_APPLICABLE"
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
            "slippage_mode": (self._cost_model.slippage.mode.value if self._cost_model is not None else "NONE"),
            "slippage_total": str(self._slippage_total),
            "roll_cost": str(roll_cost),
            "margin_peak": str(self._margin_peak),
            "margin_peak_utilization_pct": str(utilization),
            "margin_insufficient_rejects": self._margin_rejects,
            "comparable": bool(profiles)
            and all(profile.source is CostSource.BROKER_SETTLEMENT for profile in profiles),
        }

    # ---- 滚动回测公开适配接口（exit-only 释放判据/持仓摘要/warmup 预登记） ----

    def exit_only_release_reasons(self, symbol: str) -> tuple[str, ...]:
        """exit-only 释放前需等待的本实例原因（归属/持仓/未决 intent/保护单/未决换月）。"""
        reasons: list[str] = []
        ownership = self._ownership.get(symbol)
        if ownership is not None and ownership.remaining_qty > ZERO:
            reasons.append("POSITION_OPEN")
        if any(position.symbol == symbol and position.quantity > ZERO for position in self._positions.values()):
            reasons.append("BROKER_POSITION_OPEN")
        if any(intent.symbol == symbol and intent.status == "PENDING" for intent in self._pending.values()):
            reasons.append("PENDING_INTENT")
        if symbol in self._protections:
            reasons.append("PROTECTIVE_ORDER")
        if self._pending_rolls.get(symbol):
            reasons.append("PENDING_ROLL")
        return tuple(reasons)

    def exit_only_position(self, symbol: str) -> dict[str, str] | None:
        """当前活动归属的持仓摘要（direction/quantity/contract）；无持仓返回 None。"""
        ownership = self._ownership.get(symbol)
        if ownership is None or ownership.remaining_qty <= ZERO:
            return None
        return {
            "direction": str(ownership.direction),
            "quantity": str(ownership.remaining_qty),
            "contract": str(ownership.contract),
        }

    def reset_symbol_indicators(self, symbol: str) -> None:
        """滚动回测重入：清空该品种已闭合/形成中 bar 与指标序列，供 warmup 重新预热。

        新流只从重入生效日开始读取；若保留退出前的 ``_closed/_series``，指标会把
        停读期间的空档当作连续历史（或缺失 warmup），导致重入后的指标/信号错误。
        只清理行情/指标缓存；规则状态机、归属、持仓、pending、保护单与全局事件
        水位均不在此重置。
        """
        for closed_key in [key for key in self._closed if key[0] == symbol]:
            self._closed.pop(closed_key, None)
        for closed_ts_key in [key for key in self._closed_ts if key[0] == symbol]:
            self._closed_ts.pop(closed_ts_key, None)
        for forming_key in [key for key in self._forming if key[0] == symbol]:
            self._forming.pop(forming_key, None)
        for series_key in [key for key in self._series if key[0] == symbol]:
            self._series.pop(series_key, None)
        for (sym, tf), specs in self._indicator_specs.items():
            if sym != symbol:
                continue
            for name, params in specs:
                self._series[self._series_key(symbol, tf, name, params)] = _IndicatorSeries(
                    name, params, timeframe_minutes(tf)
                )

    def preload_warmup_bars(self, bars: Sequence[Bar]) -> int:
        """滚动回测 warmup：只登记已闭合 bar 到指标缓存（不产生事件/订单/状态机）。

        暂时不检查事件水位（warmup 早于回测起点）；不写 pending/ownership/成交，
        不调用规则求值。返回实际登记根数。
        """
        saved = self._watermark
        self._watermark = None
        count = 0
        try:
            for bar in bars:
                if bar.final is True and self.register_bar(bar):
                    count += 1
        finally:
            self._watermark = saved
        return count

    def finalize(self) -> None:
        """回测结束：所有未到执行窗口的 intent 一律取消（不跨 bar 保留）。"""
        for intent in list(self._pending.values()):
            self._cancel(intent, "EXECUTION_BAR_MISSING", intent.execution_open_ts)


__all__ = ["IrRuntime"]
