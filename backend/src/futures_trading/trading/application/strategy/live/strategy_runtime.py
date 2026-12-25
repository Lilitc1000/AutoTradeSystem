"""StrategyRuntime：用户代码（CODE）回测内核（无 IO）。

后仅由回测沙箱 ``backtest_sandbox_worker`` → ``_run_strategy_job`` 使用；
live IR/CODE 走 ``strategy_live_runtime``，旧 ``strategy_worker`` live 入口已删除。
``LEGACY`` 版本不可启动/不可重跑回测，本类不再承接 live 实例。

职责：
- 加载用户代码 + 参数，维护多品种/多周期历史；
- 用 SDK ``CodeContext``（与 CODE 实盘同一 API）调用 on_bar，收集声明式
  ``open/close/cancel`` 动作；
- 复用 SignalPipeline（仓位/风控/报单）；
- 回测内成交/换月重放与恢复语义。

合约命名 canonical 规则（唯一口径，禁止“看情况”）：
- **内部身份键**一律由 ``_contract_key`` 生成（strip + 小写）：持仓/订单的
  ``contract``、``_last_prices`` / ``_contract_symbols`` 的键、换月持仓匹配；
- **``instruments[symbol].contract`` 是唯一对外真相**，只用 registry 可接受
  形式（``_aligned_contract``：沿用 symbol 原样前缀，CZCE 为 ``TA505``）；
- bar 的 contract 进入运行时即归一为内部身份键；两套形式只通过
  ``_contract_key`` 比较，禁止直接比较原始字符串。
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

from futures_trading.common.instrument import Instrument, is_contract_of
from futures_trading.common.order_contract import Direction, Offset, PriceType
from futures_trading.common.risk_severity import RiskSeverity

# 身份键与月份判定统一走 common.contract_key（与 signal_pipeline 共用同一份，
# 禁止在各模块各复制一份）：``_contract_key`` 只做 strip+小写，
# ``_is_month_contract`` 额外约束 3/4 位数字且月份 01-12。
from .....common.contract_key import contract_key as _contract_key
from .....common.instrument_registry import get_instrument
from .....common.product_categories import category_of
from .....common.types import ZERO, Money, Price, Quantity
from .....strategy_sdk import (
    Bar,
    CodeContext,
    IndicatorValue,
    InstrumentView,
    IntentAction,
    LoadedStrategy,
    MembershipView,
    PositionView,
    load_strategy,
    position_view,
)
from ....domain.model.portfolio import Portfolio, PortfolioConstraints
from ....domain.model.position import Fill, Position
from ....domain.model.signal import Signal
from ....domain.model.strategy import InstanceMode, StrategyInstance
from ....domain.service.cost_model import CostModel
from ....domain.service.risk_engine import RiskEngine, RiskLimits
from ....domain.universe import GateState, UniverseGate
from ....infrastructure.backtest.backtest_broker import BacktestBroker
from ....infrastructure.messaging.bus_order_port import BusOrderPort
from ...execution import trading_day_start
from ...roll import RollVerdict
from ..backtest.signal_pipeline import SignalOutcome, SignalPipeline
from .strategy_indicator_cache import IndicatorCacheMixin
from .strategy_runtime_bars import BarsMixin
from .strategy_runtime_fills import FillsMixin
from .strategy_runtime_helpers import (
    _comparable_ts,
    _interval_name,
    _minutes,
    _pending_from_payload,
    _wilder_atr14,
)
from .strategy_runtime_observe import ObserveMixin
from .strategy_runtime_pending import PendingMixin
from .strategy_runtime_resting import RestingMixin
from .strategy_runtime_roll import RollMixin
from .strategy_runtime_signal import SignalMixin
from .strategy_runtime_types import (
    ATR_PERIOD,
    DEFAULT_GAP_ATR_MULT,
    DEFAULT_GAP_PCT,
    HISTORY_LIMIT,
    PENDING_EXPIRY_DAYS,
    PENDING_GAP_PARAM_KEY,
    RISK_BAR_FINAL_CONFLICT,
    RISK_BAR_MISSING_FINAL,
    RISK_PENDING_ACCOUNT_MISMATCH,
    RISK_PENDING_CONTRACT_INVALID,
    RISK_PENDING_DRAINING_OPEN,
    RISK_PENDING_EXPIRED,
    RISK_PENDING_GAP_EXCEEDED,
    RISK_PENDING_GAP_UNVERIFIABLE,
    RISK_PENDING_MERGED,
    RISK_PENDING_REJECTED,
    RISK_PENDING_STOP_INVALID,
    RISK_PENDING_SUPERSEDED,
    WATERMARK_STATE_KEY,
    StrategyRuntimeError,
    _LocalProtection,
    _PendingSignal,
)
from .strategy_runtime_types import (
    ROLL_ORDER_ID_PREFIXES as ROLL_ORDER_ID_PREFIXES,
)
from .strategy_runtime_types import (
    RollPositionResult as RollPositionResult,
)
from .strategy_runtime_view import _BacktestCodeRuntimeView


class _GatedBacktestCodeRuntimeView(_BacktestCodeRuntimeView):
    """auto_turnover CODE 回测 SDK 视图：membership/instrument(s) 按当根门禁状态。

    static 计划仍走父类（active=订阅集合）保持逐位不变；本视图只在
    ``universe_gate.is_auto`` 时由 ``_context`` 使用。用户代码拿不到 runtime，
    只能读 ``ctx.membership()/instrument()/instruments()`` 的只读快照。
    """

    def membership(self) -> MembershipView:
        return cast("MembershipView", cast("Any", self._runtime).gate_membership())

    def instruments(self) -> dict[str, InstrumentView]:
        return cast("dict[str, InstrumentView]", cast("Any", self._runtime).gate_instruments())

    def instrument(self, symbol: str) -> InstrumentView | None:
        return cast("InstrumentView | None", cast("Any", self._runtime).gate_instrument(str(symbol)))


class StrategyRuntime(
    ObserveMixin,
    SignalMixin,
    FillsMixin,
    BarsMixin,
    PendingMixin,
    RestingMixin,
    RollMixin,
    IndicatorCacheMixin,
):
    """单实例策略运行内核。"""

    def __init__(
        self,
        *,
        instance_id: str,
        strategy_code: str,
        params: Mapping[str, Any],
        subscriptions: Iterable[Mapping[str, str]],
        mode: str,
        capital_slice: Decimal,
        slice_peak: Decimal,
        daily_pnl: Decimal = ZERO,
        state: Mapping[str, Any] | None = None,
        recovering: bool = False,
        risk_per_trade_pct: Decimal = Decimal("0.01"),
        stop_multiplier: Decimal = Decimal("2"),
        risk_limits: RiskLimits | None = None,
        execution_interval_minutes: int | None = None,
        order_price_type: PriceType = PriceType.LIMIT,
        pending: Iterable[Mapping[str, Any]] | None = None,
        gap_limits: Mapping[str, Mapping[str, Any]] | None = None,
        runtime_account_id: int | None = None,
        draining: bool = False,
        cost_model: CostModel | None = None,
        universe_gate: UniverseGate | None = None,
    ) -> None:
        self.instance_id = instance_id
        self.loaded: LoadedStrategy = load_strategy(strategy_code)
        self.strategy = self.loaded.strategy
        self.params = dict(params)
        self.mode = InstanceMode(mode.upper())
        self.subscriptions: dict[tuple[str, int], str] = {}
        for item in subscriptions:
            symbol = str(item.get("symbol", ""))
            interval = str(item.get("interval", ""))
            if not symbol or not interval:
                raise StrategyRuntimeError("订阅必须包含 symbol/interval")
            self.subscriptions[(symbol, _minutes(interval))] = interval
        if not self.subscriptions:
            raise StrategyRuntimeError("策略实例没有订阅")

        symbols = list(dict.fromkeys(symbol for symbol, _ in self.subscriptions))
        self.instruments: dict[str, Instrument] = {}
        for symbol in symbols:
            self.instruments[symbol] = get_instrument(symbol)
        # 滚动名单门禁：static 默认 active=订阅集合（旧行为不变）；auto 由调用方
        # 注入按生效交易日的 timeline gate；成员集合只来自 gate，不从订阅反推。
        self.universe_gate: UniverseGate = universe_gate or UniverseGate.static(symbols)
        self._universe_state: GateState = self.universe_gate.initial_state()
        self.universe_gate_stats: dict[str, int] = {
            "rejected_opens": 0,
            "cancelled_pending_opens": 0,
            "cancelled_resting_opens": 0,
            "cancelled_resting_orders": 0,
            "cancelled_open_orders": 0,
            "late_open_fills_exit_only": 0,
        }

        capital = Money(Decimal(capital_slice))
        peak = Money(max(Decimal(slice_peak), Decimal(capital_slice)))
        self.instance = StrategyInstance(
            instance_id=instance_id,
            strategy_id=self.loaded.class_name,
            param_version=1,
            mode=self.mode,
            capital_slice=capital,
            slice_peak=peak,
            daily_pnl=Money(Decimal(daily_pnl)),
        )
        self.portfolio = Portfolio(
            equity=Money(Decimal(capital_slice) + Decimal(daily_pnl)),
            peak_equity=peak,
            constraints=PortfolioConstraints(),
        )
        self.portfolio.register(self.instance)

        # SIM/LIVE 成交由柜台异步回报；BACKTEST 用 BacktestBroker 同步撮合。
        self.external_fills = self.mode in {InstanceMode.SIM, InstanceMode.LIVE}
        self.broker: BacktestBroker | None = None
        if self.external_fills:
            self.order_port: BusOrderPort | BacktestBroker = BusOrderPort()
        else:
            # CODE 回测与经典/IR 同源成本口径：必须显式传入 CostModel，
            # 缺失时 BacktestBroker fail-closed，禁止静默回退 1 tick/10 元。
            self.broker = BacktestBroker(
                initial_capital=capital,
                cost_model=cost_model,
                instruments=self.instruments,
            )
            self.order_port = self.broker
        self.pipeline = SignalPipeline(RiskEngine(risk_limits), self.order_port, self.instruments)

        self.bars: dict[tuple[str, int], list[Bar]] = {key: [] for key in self.subscriptions}
        # F-82：final 决策水位——(symbol, interval) → 最后一个已决策的 final ts。
        # 从 state 的保留键恢复，保证进程/容器重启后同一 final ts 不重复决策。
        raw_state = dict(state or {})
        raw_watermarks = raw_state.pop(WATERMARK_STATE_KEY, None)
        self.final_watermarks: dict[tuple[str, int], datetime] = {}
        if isinstance(raw_watermarks, Mapping):
            for raw_key, raw_value in raw_watermarks.items():
                symbol, _, minutes_text = str(raw_key).rpartition("|")
                try:
                    minutes = int(minutes_text)
                    watermark = datetime.fromisoformat(str(raw_value))
                except (TypeError, ValueError):
                    continue
                if symbol and minutes > 0:
                    self.final_watermarks[(symbol, minutes)] = watermark
        self.state: dict[str, Any] = raw_state
        # 协议/重复观测事件（无 IO；由 sandbox worker 回传父进程写 risk_events）。
        self.observations: list[dict[str, Any]] = []
        self._observed_keys: set[tuple[str, ...]] = set()
        self.recovering = recovering
        self._trading_day = trading_day_start(datetime.now(UTC))
        self.last_bar_ts: datetime | None = None
        self.logs: list[tuple[str, str, datetime]] = []
        self._protections: list[_LocalProtection] = []
        # SIM/LIVE 成交按柜台 trade_id 幂等，重复回报不重复加仓/计盈亏。
        # 有界（5000 条）防常驻进程内存无限增长。
        self._seen_trade_ids: set[str] = set()
        self._trade_id_queue: deque[str] = deque(maxlen=5000)
        self._last_prices: dict[str, Price] = {}
        self._contract_symbols: dict[str, str] = {}
        # SDK ``ctx.indicator``：与 IR/live 同源 ``compute_indicator``，
        # 按 (symbol,timeframe,name,params) 缓存同一根闭合 bar 的结果，状态型
        # 指标（ema/atr/rsi/macd）不得在同一 bar 重复演进。
        self._indicator_states: dict[tuple[str, str, str, tuple[tuple[str, str], ...]], dict[str, object]] = {}
        self._indicator_prev: dict[tuple[str, str, str, tuple[tuple[str, str], ...]], Decimal] = {}
        self._indicator_cache: dict[tuple[str, str, str, tuple[tuple[str, str], ...]], IndicatorValue] = {}
        # B-6：换月裁决缓存（最近一根已收信号 bar 的结论，只读不重算）。
        # 实例状态：恢复持仓（restore_positions）时初始化为缺失——换月走
        # fail-closed CLOSE_ONLY + P1，禁止臆测 HOLD。
        self._verdict_seq: dict[str, int] = {}
        self._last_verdict: dict[str, RollVerdict] = {}
        self.risk_per_trade_pct = Decimal(risk_per_trade_pct)
        self.stop_multiplier = Decimal(stop_multiplier)
        self.risk_limits = risk_limits
        # 仅回测多周期引擎使用：信号周期之外，用独立执行周期撮合。
        self.execution_interval_minutes = execution_interval_minutes
        self.order_price_type = order_price_type
        # F-82 A1-6b：PENDING 镜像与品种级 gap 阈值（由父进程从 DB 注入）。
        self.gap_limits: dict[str, dict[str, Any]] = {
            str(symbol): dict(value) for symbol, value in (gap_limits or {}).items()
        }
        self.pending: dict[str, _PendingSignal] = {}
        # INV-82-15：运行期绑定账号（BACKTEST/无绑定账号为 None）。PENDING
        # 执行前必须与快照 account_id 完全一致，禁止跨账号下单。
        self.runtime_account_id = runtime_account_id
        # W-MA-D：账号切换后的旧实例。不再产生新开仓/加仓意图，只继续执行
        # 已落库的 CLOSE 减仓 PENDING 与本地保护单。
        self.draining = bool(draining)
        self._pending_ops: list[dict[str, Any]] = []
        self._executed_pending_this_bar: list[tuple[str, Direction]] = []
        # Research priority allocation: when non-None, _call_strategy only records
        # (bar, raw_bar, actions, suppress, park) and on_signal_batch processes them.
        self._defer_actions: list[tuple[Any, ...]] | None = None
        # Single-account priority allocation: OPEN orders accepted at signal
        # time fill at the next execution bar.  Count them as occupied slots /
        # sectors until the broker marks them final; otherwise two signals on
        # different bars before the same fill (e.g. Friday night -> Monday
        # open) can both pass the sector/position cap.
        self._pending_open_reservations: dict[str, dict[str, str]] = {}
        # B-02 P1：回测 resting LIMIT 挂单队列/已提交条目（LIVE/SIM 不使用）。
        self._resting_queue: list[Any] = []
        self._resting_entries: list[Any] = []
        self._resting_used_ids: set[str] = set()
        self._resting_stats: dict[str, int] = {
            "queued": 0,
            "submitted": 0,
            "filled": 0,
            "expired": 0,
            "cancelled": 0,
            "cancelled_by_roll": 0,
            "rejected": 0,
        }
        self.load_pending(pending or [])

    # ---- 恢复/启动 ----

    def load_pending(self, payloads: Iterable[Mapping[str, Any]]) -> None:
        """注入父进程从 DB 加载的 ACTIVE PENDING（解析失败按坏数据跳过）。"""
        for payload in payloads:
            try:
                pending = _pending_from_payload(payload)
            except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
                self.log(f"PENDING 注入解析失败：{type(exc).__name__}: {exc}", "ERROR")
                continue
            if pending.status != "PENDING":
                continue
            if pending.expires_at is not None and datetime.now() >= pending.expires_at:
                # 6c：过期记录由父进程统一置 EXPIRED + 风险事件；镜像不加载，
                # 避免重启后用旧意图下单（不依赖内存定时器先跑）。
                self.log(
                    f"PENDING 已过期，不加载 {pending.symbol} {pending.contract} "
                    f"pending={pending.pending_id} expires_at={pending.expires_at}",
                    "WARNING",
                )
                continue
            self.pending[pending.pending_id] = pending

    def drain_pending_ops(self) -> list[dict[str, Any]]:
        """取走待父进程落库的 PENDING 操作（create/transition）。"""
        ops = self._pending_ops
        self._pending_ops = []
        return ops

    def restore_positions(self, positions: Iterable[Mapping[str, Any]]) -> None:
        """从 PG 成交投影恢复持仓（不重复产生历史成交）。"""
        for row in positions:
            symbol = str(row.get("symbol", ""))
            contract = _contract_key(row.get("contract", ""))
            direction = Direction(str(row.get("direction", "LONG")))
            quantity = Decimal(str(row.get("quantity", "0")))
            avg_price = Decimal(str(row.get("avg_price", "0") or 0))
            if quantity <= 0 or avg_price <= 0 or not contract:
                continue
            instrument = self.instruments.get(symbol)
            if instrument is None:
                self.log(f"恢复持仓跳过未注册品种 {symbol}", "WARNING")
                continue
            position = Position(
                instance_id=self.instance_id,
                contract=contract,
                direction=direction,
                multiplier=instrument.multiplier,
            )
            position.add(Fill(Quantity(quantity), Price(avg_price)))
            today = Decimal(str(row.get("today_quantity", "0") or 0))
            position.today_quantity = Quantity(min(max(today, ZERO), quantity))
            self.instance.positions[contract] = position
            self._contract_symbols[contract] = symbol
            # 恢复后让 SignalPipeline 的回退合约与真实持仓一致；否则实时
            # 主连 payload 的 KQ/RBL8 被替换成 rb9999 后无法平掉 rb2510。
            self._sync_instrument(symbol, contract)
            self.log(f"恢复持仓 {contract} {direction.value} {quantity} @ {avg_price}")

    def preload(self, bars_by_key: Mapping[tuple[str, int], Iterable[Bar]]) -> None:
        for key, bars in bars_by_key.items():
            if key not in self.subscriptions:
                continue
            self.bars[key] = list(bars)[-HISTORY_LIMIT:]
            if self.bars[key]:
                last = self.bars[key][-1]
                self._last_prices[last.symbol] = last.close
                if last.contract:
                    # B-4：contract 键统一小写，避免 TA/ta 双键。
                    self._last_prices[_contract_key(last.contract)] = last.close
                    if is_contract_of(last.symbol, last.contract):
                        self._contract_symbols[_contract_key(last.contract)] = last.symbol

    def start(self) -> None:
        """调用 on_start；恢复模式标记贯穿到首次 live bar。"""
        ctx = self._context(self._start_bar())
        try:
            self.strategy.on_start(ctx)
        except Exception as exc:
            raise StrategyRuntimeError(f"on_start 异常：{type(exc).__name__}: {exc}") from exc

    def recover(self) -> list[SignalOutcome]:
        """恢复模式：用最后一根已收盘 bar 允许策略发出保护性平仓。

        SDK ``open`` 在恢复模式被抑制，``close`` 允许；历史 bar 不会重复
        作为正常信号回放。

        F-82：最后一根 bar 若已在该实例的水位内（重启前已决策），不得再次
        调用策略——否则 RECOVERING 本身就是一条重复报单路径。
        """
        self.recovering = True
        self.start()
        outcomes: list[SignalOutcome] = []
        last_bar = self._last_bar()
        if last_bar is not None and last_bar.final is True and not self._is_duplicate_final(last_bar):
            self.final_watermarks[(last_bar.symbol, last_bar.interval_minutes)] = last_bar.ts
            outcomes = self._call_strategy(last_bar)
        self.recovering = False
        return outcomes

    def stop(self) -> None:
        ctx = self._context(self._start_bar())
        try:
            self.strategy.on_stop(ctx)
        except Exception as exc:  # noqa: BLE001 - 用户策略 on_stop 异常只记日志，不阻断实例停止流程
            self.log(f"on_stop 异常：{type(exc).__name__}: {exc}", "ERROR")

    # ---- 事件 ----

    def _maybe_roll_trading_day(self, ts: datetime) -> None:
        """SIM/LIVE 跨 21:00 交易日边界：今仓转昨仓、日盈亏归零。"""
        if not self.external_fills:
            return
        moment = ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)
        day = trading_day_start(moment)
        if day <= self._trading_day:
            return
        for position in self.instance.positions.values():
            position.roll_new_year()
        self.instance.daily_pnl = Money(ZERO)
        self.portfolio.equity = Money(Decimal(self.instance.capital_slice))
        self._trading_day = day
        self.log(f"交易日切换 {day.date()}：今仓转昨仓，daily_pnl 归零", "INFO")

    def roll_to_new_trading_day(self) -> None:
        """交易日切换：实例与 broker 的今仓同时转昨仓（CODE 回测成本口径）。

        回测和实盘都必须按交易日清零 ``daily_pnl``；否则日亏风控会把跨天累计盈亏
        当成“当日亏损”并永久停止开新仓（2026-12-16 P0）。
        """
        for position in self.instance.positions.values():
            position.roll_new_year()
        if self.broker is not None:
            self.broker.roll_positions_to_new_day()
            self.instance.daily_pnl = Money(ZERO)
            self.portfolio.equity = self.broker.equity(self._last_prices)

    def on_bar(self, bar: Bar) -> list[SignalOutcome]:
        key = (bar.symbol, bar.interval_minutes)
        if key not in self.subscriptions:
            return []
        self._sync_universe_state(bar)
        bar = self._normalize_contract(bar)
        self._maybe_roll_trading_day(bar.ts)
        self._executed_pending_this_bar = []
        if bar.final is True and bar.provisional:
            # 2026-11-16：tick 兜底的暂定终态不得驱动决策，也不得进历史
            # （否则 TQ 缺失时 ATR/信号会读到不完整 OHLCV）。等 TQ final
            # 同 ts 到达后走正常 final 分支。
            self._observe_provisional_final(bar)
            self.last_bar_ts = bar.ts
            return []
        if bar.final is not True:
            # F-82：forming/缺字段只更新缓存，不调用用户策略。
            if bar.final is None:
                self._observe_missing_final(bar)
            watermark = self.final_watermarks.get(key)
            if watermark is None or _comparable_ts(bar.ts) > _comparable_ts(watermark):
                self._append(bar)
            self.last_bar_ts = bar.ts
            return []
        if self._is_duplicate_final(bar):
            # 同 ts final 重发/迟到 final：已决策过，绝不二次调用策略。
            self.last_bar_ts = bar.ts
            return []
        # 先推进水位再决策：策略抛异常进入恢复流程时，同一 final ts 也不得
        # 在内存层重复决策（跨重启窗口由出口幂等兜底，见 A1-4）。
        self.final_watermarks[key] = bar.ts
        self._append(bar)
        # F-82 A1-6b：先执行上一根 bar 留下的 PENDING（首价 = 本根 open），
        # 再让策略对本根 final 决策；已执行的同合约同向新信号由 _call_strategy 抑制。
        outcomes = self._execute_pending(bar)
        outcomes.extend(self._call_strategy(bar, suppress=self._executed_pending_this_bar))
        if not self.external_fills and self.broker is not None:
            filled = self.broker.on_bar(bar)
            self._apply_fills(filled)
            self._reconcile_pending_open_reservations()
            self.portfolio.equity = self.broker.equity(self._last_prices)
            self.portfolio.update_peak()
            self._process_protections(bar)
            self._expire_resting(bar)
            outcomes.extend(self._flush_resting_entries(bar))
        self.last_bar_ts = bar.ts
        return outcomes

    def on_signal_bar(self, bar: Bar, *, raw_bar: Bar | None = None) -> list[SignalOutcome]:
        """回测多周期：信号 bar 收盘 → 只产意图/报单，不立刻撮合。

        ``raw_bar`` 是同一信号 bar 的未复权形态：CODE 用复权 bar 做指标/信号，
        但绝对 stop/target 必须换算回真实价再交给原始价撮合（P0，2026-12-16）。
        """
        key = (bar.symbol, bar.interval_minutes)
        if key not in self.subscriptions:
            return []
        self._sync_universe_state(bar)
        bar = self._normalize_contract(bar)
        self._maybe_roll_trading_day(bar.ts)
        self._append(bar)
        # 回测多周期由引擎在下一根 open 撮合，不进入实盘 PENDING 语义。
        outcomes = self._call_strategy(bar, park_untradable=False, raw_bar=raw_bar)
        if not self.external_fills and self.broker is not None:
            outcomes.extend(self._flush_resting_entries(bar))
        # B-6：on_signal_bar 后更新换月裁决缓存（不重放 on_bar、只读既有
        # 结论，INV-B6-2）；恢复路径走 _call_strategy 直调，不经过此处，
        # 恢复持仓的裁决保持缺失 → fail-closed。
        self._update_roll_verdict(bar, outcomes)
        self.last_bar_ts = bar.ts
        return outcomes

    @property
    def priority_mode(self) -> bool:
        """Single-account priority batch mode (research, BACKTEST only)."""
        return (
            self.mode is InstanceMode.BACKTEST
            and self.broker is not None
            and str(self.params.get("allocation_mode", "")) == "priority"
        )

    def _reconcile_pending_open_reservations(self) -> None:
        if not self._pending_open_reservations:
            return
        broker = self.broker
        if broker is None:
            self._pending_open_reservations.clear()
            return
        orders = getattr(broker, "orders", {})
        for order_id in list(self._pending_open_reservations):
            order = orders.get(order_id)
            if order is None or bool(getattr(order, "is_final", False)):
                self._pending_open_reservations.pop(order_id, None)

    def _reserved_open_symbols(self) -> list[tuple[str, str]]:
        self._reconcile_pending_open_reservations()
        return [(str(item["symbol"]), str(item["category"])) for item in self._pending_open_reservations.values()]

    def on_signal_batch(self, batch: list[tuple[Bar, Bar | None]]) -> list[SignalOutcome]:
        """Process all signal bars at one timestamp, then allocate OPEN intents.

        Strategy callbacks run in the engine's normal order and emit actions;
        actions are deferred until all callbacks at this timestamp have finished.
        Non-OPEN actions run first (closes / protective updates / cancels), then
        OPEN intents are sorted by descending ``priority`` and funded under the
        account's max-position and market-center sector caps. Orders are
        submitted in that sorted order, so the broker's sequential margin check
        at the next execution bar funds the highest-priority signals first.
        """
        if not self.priority_mode:
            out: list[SignalOutcome] = []
            for bar, raw_bar in batch:
                out.extend(self.on_signal_bar(bar, raw_bar=raw_bar))
            return out
        self._defer_actions = []
        try:
            for bar, raw_bar in batch:
                # Same setup/side effects as normal on_signal_bar; _call_strategy
                # sees _defer_actions and only records the emitted actions.
                self.on_signal_bar(bar, raw_bar=raw_bar)
            collected = list(self._defer_actions)
        finally:
            self._defer_actions = None
        outcomes: list[SignalOutcome] = []
        # 1) Non-OPEN actions first, in original bar/action order.
        for bar, raw_bar, actions, suppress, park_untradable in collected:
            non_open = [action for action in actions if action.action != "OPEN"]
            if non_open:
                outcomes.extend(
                    self._apply_actions(
                        non_open,
                        bar,
                        raw_bar=raw_bar,
                        suppress=suppress,
                        park_untradable=park_untradable,
                    )
                )
        # 2) OPEN intents: descending priority, then symbol, then original order.
        open_items: list[tuple[IntentAction, Bar, Bar | None, tuple[Any, ...]]] = []
        for bar, raw_bar, actions, suppress, park_untradable in collected:
            for action in actions:
                if action.action == "OPEN":
                    open_items.append((action, bar, raw_bar, (suppress, park_untradable)))
        open_items.sort(
            key=lambda item: (
                -(float(item[0].priority) if item[0].priority is not None else 0.0),
                str(item[0].symbol).lower(),
            )
        )
        occupied = [p.symbol for p in self.positions()]
        occupied_set = set(occupied)
        category_counts: dict[str, int] = {}
        for symbol in occupied:
            cat = category_of(symbol)
            category_counts[cat] = category_counts.get(cat, 0) + 1
        # Pending OPEN orders submitted at earlier signal timestamps (same
        # account, not yet filled) already reserve a symbol slot and sector.
        for pending_symbol, pending_category in self._reserved_open_symbols():
            if pending_symbol not in occupied_set:
                occupied.append(pending_symbol)
                occupied_set.add(pending_symbol)
                category_counts[pending_category] = category_counts.get(pending_category, 0) + 1
        sector_cap = int(self.params.get("sector_cap", 0) or 0)
        max_positions = int(self.params.get("max_positions", 0) or 0)
        for action, bar, raw_bar, (suppress, park_untradable) in open_items:
            symbol = action.symbol
            if action.error:
                outcomes.extend(
                    self._apply_actions(
                        [action], bar, raw_bar=raw_bar, suppress=suppress, park_untradable=park_untradable
                    )
                )
                continue
            category = category_of(symbol)
            if symbol in occupied_set:
                self.log(
                    f"优先级分配跳过 {symbol}：已有持仓或待成交开仓",
                    "INFO",
                    bar.ts,
                )
                continue
            if max_positions > 0 and len(occupied) >= max_positions:
                self.log(
                    f"优先级分配跳过 {symbol}：已达最大持仓品种数 {max_positions}",
                    "INFO",
                    bar.ts,
                )
                continue
            if sector_cap > 0 and category_counts.get(category, 0) >= sector_cap:
                self.log(
                    f"优先级分配跳过 {symbol}：板块 {category} 已达上限 {sector_cap}",
                    "INFO",
                    bar.ts,
                )
                continue
            result = self._apply_actions(
                [action], bar, raw_bar=raw_bar, suppress=suppress, park_untradable=park_untradable
            )
            outcomes.extend(result)
            if any(outcome.status == "EXECUTED" for outcome in result):
                occupied.append(symbol)
                occupied_set.add(symbol)
                category_counts[category] = category_counts.get(category, 0) + 1
                for outcome in result:
                    if outcome.status == "EXECUTED" and outcome.order_id:
                        self._pending_open_reservations[str(outcome.order_id)] = {
                            "symbol": str(symbol),
                            "category": str(category),
                        }
        # Update roll verdicts with the real outcomes for each signal bar.
        for bar, _raw_bar, _actions, _suppress, _park_untradable in collected:
            sub = [
                outcome for outcome in outcomes if outcome.signal.symbol == bar.symbol and outcome.signal.ts == bar.ts
            ]
            self._update_roll_verdict(bar, sub)
        if batch:
            self.last_bar_ts = batch[-1][0].ts
        return outcomes

    def on_execution_bar(self, bar: Bar) -> None:
        """回测多周期：执行 bar 收盘 → 先撮合上一事件挂单，再记账。"""
        self._sync_universe_state(bar)
        bar = self._normalize_contract(bar)
        self._append(bar)
        if not self.external_fills and self.broker is not None:
            filled = self.broker.on_bar(bar)
            self._apply_fills(filled)
            self.portfolio.equity = self.broker.equity(self._last_prices)
            self.portfolio.update_peak()
            self._process_protections(bar)
            self._expire_resting(bar)
        self.last_bar_ts = bar.ts

    def apply_fill(self, order: Any) -> None:
        """SIM/LIVE：trade.fill 回报应用到本地持仓。"""
        self._apply_fills([order])

    def drain_orders(self) -> list[Any]:
        if isinstance(self.order_port, BusOrderPort):
            return self.order_port.drain()
        return []

    def pop_logs(self) -> list[tuple[str, str, datetime]]:
        logs = self.logs
        self.logs = []
        return logs

    # ---- 滚动名单门禁（auto_turnover CODE 回测适配；static 整段不生效） ----

    def _sync_universe_state(self, bar: Bar) -> GateState:
        """按 bar 所属交易日取门禁状态，并在首根前取消被拒品种的开仓待办。

        只对 auto 生效：static 计划 state 恒为订阅集合，不取消任何既有行为。
        取消发生在 ``_execute_pending`` / ``broker.on_bar`` 之前（T 首根前），
        CLOSE 与保护单不受影响。
        """
        state = self.universe_gate.state_for_moment(bar.ts)
        self._universe_state = state
        if self.universe_gate.is_auto:
            self._cancel_gated_opens_for_state(state, bar.ts)
        return state

    def _cancel_gated_opens_for_state(self, state: GateState, ts: datetime) -> None:
        # 1) PENDING 信号（含不可交易时段 park 的意图）：只取消非 CLOSE 意图。
        for pending in list(self.pending.values()):
            if pending.status != "PENDING" or pending.intent_hint == "CLOSE":
                continue
            denial = state.open_denial(pending.symbol)
            if denial is None:
                continue
            self.pending.pop(pending.pending_id, None)
            self.universe_gate_stats["cancelled_pending_opens"] += 1
            self._pending_ops.append(
                {
                    "op": "transition",
                    "pending_id": pending.pending_id,
                    "status": "CANCELLED",
                    "reason": denial,
                    "risk_rule": denial,
                    "risk": {
                        "rule": denial,
                        "severity": RiskSeverity.MEDIUM,
                        "detail": {
                            "pending_id": pending.pending_id,
                            "signal_id": pending.signal_id,
                            "symbol": pending.symbol,
                            "contract": pending.contract,
                            "direction": pending.direction.value,
                            "intent_hint": pending.intent_hint,
                            "gate": "universe",
                        },
                    },
                }
            )
            self.log(
                f"滚动名单门禁取消开仓 PENDING {pending.symbol} pending={pending.pending_id} {denial}",
                "WARNING",
                ts,
            )
        # 2) resting LIMIT 入场：未提交队列 + 已提交挂单均撤；不触碰 CLOSE/保护单。
        for entry in list(self._resting_queue):
            if state.open_denial(entry.symbol) is None:
                continue
            self._resting_queue.remove(entry)
            self._resting_stats["cancelled"] = self._resting_stats.get("cancelled", 0) + 1
            self.universe_gate_stats["cancelled_resting_opens"] += 1
            self.log(f"滚动名单门禁取消未提交限价挂单 {entry.symbol} id={entry.client_order_id}", "WARNING", ts)
        broker_for_resting = self.broker
        for entry in list(self._resting_entries):
            if state.open_denial(entry.symbol) is None:
                continue
            order = broker_for_resting.orders.get(entry.order_id or "") if broker_for_resting is not None else None
            if order is not None and not order.is_final and broker_for_resting is not None:
                broker_for_resting.cancel(order.order_id)
                self.universe_gate_stats["cancelled_resting_orders"] += 1
            self._resting_entries.remove(entry)
            self._resting_stats["cancelled"] = self._resting_stats.get("cancelled", 0) + 1
            self.universe_gate_stats["cancelled_resting_opens"] += 1
            self.log(
                f"滚动名单门禁撤单限价入场 {entry.symbol} id={entry.client_order_id} order={entry.order_id}",
                "WARNING",
                ts,
            )
        # 3) 已提交未成交的 broker 开仓单（市价 next_open / 残余 LIMIT）：首根撮合前撤。
        broker = self.broker
        if broker is not None:
            for order in list(broker.orders.values()):
                if order.is_final or order.offset is not Offset.OPEN:
                    continue
                if state.open_denial(order.symbol) is None:
                    continue
                broker.cancel(order.order_id)
                self.universe_gate_stats["cancelled_open_orders"] += 1
                self.log(
                    f"滚动名单门禁撤单开仓 order={order.order_id} {order.symbol} {order.direction.value}",
                    "WARNING",
                    ts,
                )

    def _gate_rejection_outcome(self, action: Any, bar: Bar, denial: str) -> SignalOutcome:
        """信号→意图产生处拒绝 OPEN/OPEN_LIMIT（记 REJECTED/UNIVERSE_*）。"""
        self.universe_gate_stats["rejected_opens"] += 1
        symbol = str(getattr(action, "symbol", ""))
        action_name = str(getattr(action, "action", "OPEN"))
        try:
            direction = Direction(str(getattr(action, "direction", "LONG")))
        except ValueError:
            direction = Direction.LONG
        signal = Signal(
            instance_id=self.instance_id,
            symbol=symbol,
            direction=direction,
            ts=bar.ts,
            reason=f"{denial}:{getattr(action, 'reason', None) or action_name}",
        )
        self.log(f"滚动名单门禁拒绝开仓 {symbol} action={action_name} reason={denial}", "WARNING", bar.ts)
        return SignalOutcome(signal, "REJECTED", denial)

    def _apply_actions(
        self,
        actions: Iterable[IntentAction],
        bar: Bar,
        *,
        raw_bar: Bar | None = None,
        suppress: Iterable[tuple[str, Direction]] = (),
        park_untradable: bool = True,
    ) -> list[SignalOutcome]:
        """门禁第一层：auto 下在动作转 Signal / 入 resting 队列之前拒绝开仓类动作。"""
        action_list = list(actions)
        if not self.universe_gate.is_auto:
            return super()._apply_actions(
                action_list, bar, raw_bar=raw_bar, suppress=suppress, park_untradable=park_untradable
            )
        state = self._universe_state or self.universe_gate.state_for_moment(bar.ts)
        allowed: list[IntentAction] = []
        rejected: list[SignalOutcome] = []
        for action in action_list:
            if action.action in ("OPEN", "OPEN_LIMIT"):
                denial = state.open_denial(str(action.symbol))
                if denial is not None:
                    rejected.append(self._gate_rejection_outcome(action, bar, denial))
                    continue
            allowed.append(action)
        outcomes = super()._apply_actions(
            allowed, bar, raw_bar=raw_bar, suppress=suppress, park_untradable=park_untradable
        )
        return rejected + outcomes

    def _execute_pending_signal(self, pending: _PendingSignal, bar: Bar, first_price: Decimal) -> SignalOutcome | None:
        """门禁第二层：PENDING 执行前复核净意图；非 CLOSE 且被拒则作废不下单。"""
        if self.universe_gate.is_auto:
            state = self._universe_state or self.universe_gate.state_for_moment(bar.ts)
            denial = state.open_denial(pending.symbol)
            if denial is not None:
                intent = self._net_intent(pending.direction, pending.symbol, pending.contract, first_price)
                if intent != "CLOSE":
                    self.pending.pop(pending.pending_id, None)
                    self.universe_gate_stats["cancelled_pending_opens"] += 1
                    detail = {
                        "pending_id": pending.pending_id,
                        "signal_id": pending.signal_id,
                        "symbol": pending.symbol,
                        "contract": pending.contract,
                        "direction": pending.direction.value,
                        "intent_hint": pending.intent_hint,
                        "recomputed_intent": intent,
                        "first_price": str(first_price),
                        "gate": "universe",
                    }
                    self._pending_ops.append(
                        {
                            "op": "transition",
                            "pending_id": pending.pending_id,
                            "status": "CANCELLED",
                            "reason": denial,
                            "risk_rule": denial,
                            "risk": {
                                "rule": denial,
                                "severity": RiskSeverity.MEDIUM,
                                "detail": detail,
                            },
                        }
                    )
                    self.log(
                        f"滚动名单门禁拒绝执行开仓 PENDING {pending.symbol} pending={pending.pending_id} {denial}",
                        "WARNING",
                        bar.ts,
                    )
                    return None
        return super()._execute_pending_signal(pending, bar, first_price)

    def _apply_fills(self, filled: list[Any]) -> None:
        """生效后迟到开仓成交：持仓保留（进入 exit-only），拒绝后续新开。"""
        if self.universe_gate.is_auto:
            state = self._universe_state
            for order in filled:
                if getattr(order, "offset", None) is not Offset.OPEN:
                    continue
                symbol = str(getattr(order, "symbol", ""))
                if state.open_denial(symbol) is None:
                    continue
                self.universe_gate_stats["late_open_fills_exit_only"] += 1
                self.log(
                    f"生效后迟到开仓成交 {symbol} order={getattr(order, 'order_id', '')} → 仅平仓持有",
                    "WARNING",
                )
        super()._apply_fills(filled)

    # ---- SDK 只读视图（auto 回测按当前门禁状态；static 走旧视图） ----

    def gate_membership(self) -> MembershipView:
        state = self._universe_state or self.universe_gate.initial_state()
        return MembershipView(
            active=state.active,
            exit_only=state.exit_only,
            staged=state.staged,
            entry_blocked=state.entry_blocked,
            effective_trading_day=state.effective_trading_day,
        )

    def gate_instruments(self) -> dict[str, InstrumentView]:
        state = self._universe_state or self.universe_gate.initial_state()
        views: dict[str, InstrumentView] = {}
        for symbol in sorted(state.subscribed_symbols):
            view = self.gate_instrument(symbol)
            if view is not None:
                views[symbol] = view
        return views

    def gate_instrument(self, symbol: str) -> InstrumentView | None:
        state = self._universe_state or self.universe_gate.initial_state()
        if symbol not in state.subscribed_symbols:
            return None
        instrument = self.instruments.get(symbol)
        if instrument is None:
            return None
        exchange = getattr(instrument.exchange, "value", instrument.exchange)
        return InstrumentView(
            symbol=instrument.symbol,
            name=instrument.name,
            exchange=exchange,
            multiplier=instrument.multiplier,
            tick_size=instrument.tick_size,
            margin_rate=instrument.margin_rate,
        )

    # ---- 滚动回测公开适配接口（exit-only 释放判据/持仓摘要/重入清理） ----

    def exit_only_release_reasons(self, symbol: str) -> tuple[str, ...]:
        """exit-only 释放前需等待的本实例原因（持仓/意图/挂单/保护单/订单）。

        只读；仅本实例 + 当前绑定账户范围（回测账户=实例），不把其他策略/手工
        账户持仓当成本实例持仓，也不作为“已清仓”的替代证据。
        """
        reasons: list[str] = []
        if self.position(symbol) is not None:
            reasons.append("POSITION_OPEN")
        if any(pending.status == "PENDING" and pending.symbol == symbol for pending in self.pending.values()):
            reasons.append("PENDING_SIGNAL")
        if any(entry.symbol == symbol for entry in self._resting_queue):
            reasons.append("RESTING_QUEUE")
        if any(entry.symbol == symbol for entry in self._resting_entries):
            reasons.append("RESTING_ORDER")
        if any(getattr(protection, "symbol", "") == symbol for protection in self._protections):
            reasons.append("PROTECTIVE_ORDER")
        broker = self.broker
        if broker is not None:
            if any(order.symbol == symbol and not order.is_final for order in broker.orders.values()):
                reasons.append("PENDING_ORDER")
            if any(
                not position.is_flat() and self._symbol_of(position.contract) == symbol
                for position in broker.positions.values()
            ):
                reasons.append("BROKER_POSITION_OPEN")
        return tuple(reasons)

    def exit_only_position(self, symbol: str) -> dict[str, str] | None:
        """当前本实例该品种持仓摘要（direction/quantity/contract）；无持仓返回 None。"""
        position = self.position(symbol)
        if position is None:
            return None
        direction = getattr(position.direction, "value", position.direction)
        return {
            "direction": str(direction),
            "quantity": str(position.quantity),
            "contract": str(position.contract),
        }

    def reset_symbol_indicators(self, symbol: str) -> None:
        """清空某品种指标缓存/增量状态（滚动重入时 warmup 重新预热；不影响其他品种）。"""
        for key in [key for key in self._indicator_states if key[0] == symbol]:
            self._indicator_states.pop(key, None)
        for key in [key for key in self._indicator_prev if key[0] == symbol]:
            self._indicator_prev.pop(key, None)
        for key in [key for key in self._indicator_cache if key[0] == symbol]:
            self._indicator_cache.pop(key, None)

    # ---- Context API ----

    def history(self, symbol: str, minutes: int, n: int) -> list[Bar]:
        bars = self.bars.get((symbol, minutes), [])
        return bars[-n:] if n > 0 else list(bars)

    def position(self, symbol: str) -> PositionView | None:
        candidates = [
            position for position in self.instance.open_positions() if self._symbol_of(position.contract) == symbol
        ]
        if not candidates:
            return None
        if len(candidates) == 1:
            return position_view(candidates[0], symbol)
        quantity = sum((Decimal(p.quantity) for p in candidates), ZERO)
        if quantity <= 0:
            return None
        avg = sum((Decimal(p.avg_price or 0) * Decimal(p.quantity) for p in candidates), ZERO) / quantity
        direction = Direction.LONG if candidates[0].direction is Direction.LONG else Direction.SHORT
        return PositionView(
            symbol=symbol,
            contract=candidates[0].contract,
            direction=direction,
            quantity=quantity,
            avg_price=avg,
        )

    def positions(self) -> list[PositionView]:
        return [
            position_view(position, self._symbol_of(position.contract)) for position in self.instance.open_positions()
        ]

    @property
    def equity(self) -> Decimal:
        if self.broker is not None:
            return Decimal(self.broker.equity(self._last_prices))
        return Decimal(self.portfolio.equity)

    @property
    def available_margin(self) -> Decimal:
        return self.equity

    def log(self, message: str, level: str = "INFO", ts: datetime | None = None) -> None:
        self.logs.append((level.upper(), message, ts or datetime.now()))

    def save_state(self, state: Mapping[str, Any]) -> None:
        self.state = dict(state)

    def export_state(self) -> dict[str, Any]:
        """导出用户 state + F-82 决策水位（供父进程持久化）。"""
        state = dict(self.state)
        state[WATERMARK_STATE_KEY] = {
            f"{symbol}|{minutes}": ts.isoformat() for (symbol, minutes), ts in self.final_watermarks.items()
        }
        return state

    def drain_observations(self) -> list[dict[str, Any]]:
        """取走协议/重复观测事件（父进程写 risk_events 后清空）。"""
        observations = self.observations
        self.observations = []
        return observations

    # ---- 内部 ----

    def _context(self, bar: Bar) -> CodeContext:
        """构造 SDK ``CodeContext``（与 CODE 实盘同一公开 API）。

        runtime 只暴露只读视图与声明式动作；用户代码不可写 runtime，也拿不到
        ``self.bars`` / ``self.state`` 等同名可写属性。
        """
        view: _BacktestCodeRuntimeView = (
            _GatedBacktestCodeRuntimeView(self) if self.universe_gate.is_auto else _BacktestCodeRuntimeView(self)
        )
        return CodeContext(
            runtime=view,
            bar=bar,
            params=self.params,
            state=dict(self.state),
            recovering=self.recovering,
            now=bar.ts + timedelta(minutes=bar.interval_minutes),
        )


__all__ = [
    "ATR_PERIOD",
    "DEFAULT_GAP_ATR_MULT",
    "DEFAULT_GAP_PCT",
    "HISTORY_LIMIT",
    "PENDING_EXPIRY_DAYS",
    "PENDING_GAP_PARAM_KEY",
    "RISK_BAR_FINAL_CONFLICT",
    "RISK_BAR_MISSING_FINAL",
    "RISK_PENDING_ACCOUNT_MISMATCH",
    "RISK_PENDING_CONTRACT_INVALID",
    "RISK_PENDING_DRAINING_OPEN",
    "RISK_PENDING_EXPIRED",
    "RISK_PENDING_GAP_EXCEEDED",
    "RISK_PENDING_GAP_UNVERIFIABLE",
    "RISK_PENDING_MERGED",
    "RISK_PENDING_REJECTED",
    "RISK_PENDING_STOP_INVALID",
    "RISK_PENDING_SUPERSEDED",
    "WATERMARK_STATE_KEY",
    "StrategyRuntime",
    "StrategyRuntimeError",
    "_interval_name",
    "_minutes",
    "_wilder_atr14",
]
