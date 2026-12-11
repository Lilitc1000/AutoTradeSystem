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

import uuid
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from futures_trading.common.instrument import Instrument, is_contract_of
from futures_trading.common.order_contract import Direction, Offset, PriceType
from futures_trading.common.risk_severity import RiskSeverity

from .....common.contract_key import contract_key as _contract_key
from .....common.contract_key import is_month_contract as _is_month_contract
from .....common.instrument_registry import get_instrument
from .....common.types import ZERO, Money, Price, Quantity
from .....strategy_sdk import (
    Bar,
    CodeContext,
    IndicatorValue,
    IntentAction,
    LoadedStrategy,
    OrderView,
    PositionView,
    load_strategy,
    position_view,
)
from ....domain.model.order import Order
from ....domain.model.portfolio import Portfolio, PortfolioConstraints
from ....domain.model.position import Fill, Position
from ....domain.model.signal import Signal
from ....domain.model.strategy import InstanceMode, StrategyInstance
from ....domain.service.cost_model import CostModel
from ....domain.service.risk_engine import RiskEngine
from ....domain.strategy_ir.indicators import compute_indicator
from ....infrastructure.backtest.backtest_broker import BacktestBroker
from ....infrastructure.messaging.bus_order_port import BusOrderPort
from ....infrastructure.trading_sessions import is_tradable
from ...execution import trading_day_start
from ...roll import (
    ROLL_VERDICT_MAX_LAG,
    EventRollPriceAnchor,
    RollEvent,
    RollExecutionPlan,
    RollExecutor,
    RollLeg,
    RollVerdict,
)
from ..backtest.signal_pipeline import SignalOutcome, SignalPipeline

HISTORY_LIMIT = 5000

# 回测换月两腿订单前缀：报告按这些 order_id 从 trade_log 汇总 roll_cost，
# 与 commission_total（含换月）区分分项与合计（成本设计 §7）。
ROLL_CLOSE_ORDER_PREFIX = "ROLL-C-"
ROLL_OPEN_ORDER_PREFIX = "ROLL-O-"
ROLL_ORDER_ID_PREFIXES = (ROLL_CLOSE_ORDER_PREFIX, ROLL_OPEN_ORDER_PREFIX)

# F-82：决策去重水位的持久化保留键（随 strategy_instances.state 保存）。
# 水位必须独立于用户 state 的普通键：用户 ctx.state 可被整体覆盖，但
# 本键在 runtime 内部独立维护，导出时再合并，避免用户代码误清空后重启重放。
WATERMARK_STATE_KEY = "__final_watermarks__"
# 实时 payload 缺 final 字段（旧发布端/坏消息）：fail-closed 不决策。
RISK_BAR_MISSING_FINAL = "BAR_SCHEMA_MISSING_FINAL"
# 同一 ts 的 final 重发内容不同：保留首个决策，写 P1 风险事件。
RISK_BAR_FINAL_CONFLICT = "BAR_FINAL_CONFLICT"
# tick 兜底的 provisional final（TQ 未到）：不决策、不写历史，等 TQ final。
RISK_BAR_PROVISIONAL_FINAL = "BAR_PROVISIONAL_FINAL"

# ---- F-82 A1-6b：PENDING 与跳空保护（设计 §1A.6/§1A.7）----
# 策略参数键：params.pending_gap = {"atr_mult": 1.0, "pct": 0.005}
PENDING_GAP_PARAM_KEY = "pending_gap"
# 全局默认（品种 gap_limits / 策略参数缺失时兜底）
DEFAULT_GAP_ATR_MULT = Decimal("1.0")
DEFAULT_GAP_PCT = Decimal("0.005")
# 无任何 final bar 时的兜底上限（D-82-10）；6b 只落库，过期判定在 6c。
PENDING_EXPIRY_DAYS = 10
# ATR14 口径固定为 Wilder（见 _wilder_atr14），不得与 _atr 的 SMA 混用。
ATR_PERIOD = 14

RISK_PENDING_GAP_EXCEEDED = "PENDING_GAP_EXCEEDED"
RISK_PENDING_GAP_UNVERIFIABLE = "PENDING_GAP_UNVERIFIABLE"
RISK_PENDING_STOP_INVALID = "PENDING_STOP_INVALID"
RISK_PENDING_CONTRACT_INVALID = "PENDING_CONTRACT_INVALID"
# INV-82-15：PENDING 快照账号与运行期绑定账号不一致（停机换账号后重启）
# 必须 fail-closed 不执行，写 P1 风险事件。
RISK_PENDING_ACCOUNT_MISMATCH = "PENDING_ACCOUNT_MISMATCH"
# 6c（D-82-8 A）：同向同合约保留最早，新信号只留观测，不静默丢弃。
RISK_PENDING_MERGED = "PENDING_MERGED"
# 6c（INV-82-16）：反向新信号替代旧 PENDING，旧记录置 SUPERSEDED。
RISK_PENDING_SUPERSEDED = "PENDING_SUPERSEDED"
# 6c（D-82-10）：超过 expires_at 仍无可执行首价，不执行。
RISK_PENDING_EXPIRED = "PENDING_NO_MARKET"
# 6c：PENDING 重建信号后 pipeline 拒绝/忽略（无订单），必须留审计/风险事件。
RISK_PENDING_REJECTED = "PENDING_REJECTED"
# W-MA-D：DRAINING 实例只允许减仓，不执行任何开仓/加仓（含旧 OPEN PENDING）。
RISK_PENDING_DRAINING_OPEN = "PENDING_DRAINING_OPEN"
# B-4（设计 §3）：换月后旧合约仍有活仓时旧价不得删除（删了 equity 会静默漏算），
# 必须留风险事件暴露「该腿未换」。
RISK_ROLL_OLD_PRICE_RETAINED = "ROLL_OLD_PRICE_RETAINED"
# B-6：换月裁决缺失/超时（>3 个信号 bar 周期）——fail-closed 只平旧不开新，
# 禁止臆测 HOLD（P1 风险事件）。
RISK_ROLL_VERDICT_MISSING = "RISK_ROLL_VERDICT_MISSING"
# B-6：CLOSE_ONLY 留痕（INFO，平旧腿是真实成交，含裁决快照）。
ROLL_CLOSE_ONLY_EVENT = "ROLL_CLOSE_ONLY"


@dataclass(frozen=True)
class RollPositionResult:
    """roll_position 结果（B-6）：分支与裁决快照，供事件行映射与报告归因。

    ``handled`` 是处理过的持仓桶数（与旧 int 返回值同义）；``close_only``
    表示本轮只平旧不开新（status=CLOSE_ONLY，不计入 roll_executed_count）；
    ``reason`` 区分 SIGNAL_EXIT / VERDICT_MISSING / VERDICT_STALE。
    """

    handled: int = 0
    close_only: bool = False
    reason: str = ""
    verdict_action: str | None = None
    verdict_direction: str | None = None
    verdict_ts: str | None = None


def _is_close_intent(value: Any) -> bool:
    """统一 intent_hint 大小写/空白（历史行可能是 close/Close）。"""
    return str(value or "").strip().upper() == "CLOSE"


def _positive_decimal(value: Any) -> Decimal | None:
    """解析正数配置；非法/非有限/<=0 返回 None（交由下一优先级兜底）。"""
    if value is None or value == "":
        return None
    try:
        result = Decimal(str(value))
    except (ArithmeticError, ValueError):
        return None
    return result if result.is_finite() and result > ZERO else None


# 身份键与月份判定统一走 common.contract_key（与 signal_pipeline 共用同一份，
# 禁止在本模块/管线各复制一份）：``_contract_key`` 只做 strip+小写，
# ``_is_month_contract`` 额外约束 3/4 位数字且月份 01-12。


def _aligned_contract(symbol: str, contract: str) -> str:
    """按品种大小写对齐 contract 前缀（Instrument 要求原样前缀）。

    CZCE：品种 ``TA``、行情/事件侧合约 ``ta2701``；``Instrument.__post_init__``
    要求 ``contract.startswith(symbol)``，这里只对齐大小写，不改品种与月份。
    """
    if contract.startswith(symbol):
        return contract
    if contract[: len(symbol)].lower() == symbol.lower():
        return f"{symbol}{contract[len(symbol):]}"
    return contract


def _wilder_atr14(bars: list[Bar], period: int = ATR_PERIOD) -> Decimal | None:
    """Wilder ATR14（F-82 A1-6b / C-6）。

    用信号 bar 及之前历史；TR 从上一次 close 起算。历史不足 ``period`` 个
    TR、ATR<=0 或非有限 → ``None``，由调用方回退 PCT（不得用 ``_atr`` 的
    ``1`` 兜底参与 gap 检查）。
    """
    if len(bars) < period + 1:
        return None
    true_ranges: list[Decimal] = []
    previous_close = Decimal(bars[0].close)
    for bar in bars[1:]:
        high = Decimal(bar.high)
        low = Decimal(bar.low)
        close = Decimal(bar.close)
        true_ranges.append(
            max(high - low, abs(high - previous_close), abs(low - previous_close))
        )
        previous_close = close
    if len(true_ranges) < period:
        return None
    atr = sum(true_ranges[:period], ZERO) / Decimal(period)
    for true_range in true_ranges[period:]:
        atr = (atr * Decimal(period - 1) + true_range) / Decimal(period)
    if not atr.is_finite() or atr <= ZERO:
        return None
    return atr


def _comparable_ts(ts: datetime) -> datetime:
    """统一到同一基准比较时间戳（生产链路全部是 naive 本地时间）。

    测试/历史数据可能带 tz；去掉 tzinfo 只用于水位比较，不做时区换算
    （容器 TZ=Asia/Shanghai，禁止自行 +8，见 AGENTS.md 硬性约定 #1）。
    """
    return ts.replace(tzinfo=None)


def _same_bar_values(left: Bar, right: Bar) -> bool:
    """比较同一 ts 的两根 bar 的 OHLCV 是否等价（final 冲突检测）。"""
    return (
        Decimal(left.open) == Decimal(right.open)
        and Decimal(left.high) == Decimal(right.high)
        and Decimal(left.low) == Decimal(right.low)
        and Decimal(left.close) == Decimal(right.close)
        and Decimal(left.volume) == Decimal(right.volume)
        and Decimal(left.open_interest) == Decimal(right.open_interest)
    )



@dataclass(frozen=True)
class _PendingSignal:
    """沙箱内 PENDING 镜像（旧 worker 内存态；DB 唯一活动意图表为
    ``strategy_order_intents``，旧 pending 表已归档停写）。

    执行时除 ``first_price``/gap 证据外不得重算任何快照字段（INV-82-8）。
    """

    pending_id: str
    signal_id: str
    signal_reason: str
    symbol: str
    contract: str
    interval_minutes: int
    direction: Direction
    signal_ts: datetime
    signal_bar_close: Decimal
    atr14_at_signal: Decimal | None
    gap_atr_mult: Decimal
    gap_pct: Decimal
    stop_loss: Decimal | None = None
    take_profit: Decimal | None = None
    trailing_mode: str = "NONE"
    trail_distance: Decimal | None = None
    intent_hint: str = "UNKNOWN"
    account_id: int | None = None
    strategy_version_pk: int | None = None
    status: str = "PENDING"
    # 6c：DB 落库时冻结的创建/到期时间；None 表示历史镜像（不参与过期判定）。
    created_at: datetime | None = None
    expires_at: datetime | None = None

    def payload(self) -> dict[str, Any]:
        """回传父进程的创建快照（datetime/Decimal 由 JSON 编码转字符串）。"""
        return {
            "pending_id": self.pending_id,
            "signal_id": self.signal_id,
            "signal_reason": self.signal_reason,
            "symbol": self.symbol,
            "contract": self.contract,
            "interval_minutes": self.interval_minutes,
            "direction": self.direction.value,
            "intent_hint": self.intent_hint,
            "signal_ts": self.signal_ts.isoformat(),
            "signal_bar_close": str(self.signal_bar_close),
            "atr14_at_signal": (
                str(self.atr14_at_signal) if self.atr14_at_signal is not None else None
            ),
            "gap_atr_mult": str(self.gap_atr_mult),
            "gap_pct": str(self.gap_pct),
            "stop_loss": str(self.stop_loss) if self.stop_loss is not None else None,
            "take_profit": str(self.take_profit) if self.take_profit is not None else None,
            "trailing_mode": self.trailing_mode,
            "trail_distance": (
                str(self.trail_distance) if self.trail_distance is not None else None
            ),
            "account_id": self.account_id,
            "strategy_version_pk": self.strategy_version_pk,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
        }


def _optional_datetime(value: Any) -> datetime | None:
    """解析可选 ISO 时间（缺字段/空串 → None；tz 统一去时区比较）。"""
    if value in (None, ""):
        return None
    return _comparable_ts(datetime.fromisoformat(str(value)))


def _pending_from_payload(payload: Mapping[str, Any]) -> _PendingSignal:
    """解析父进程/DB 注入的 PENDING（缺字段抛 ValueError 由调用方跳过）。"""
    direction = Direction(str(payload["direction"]))
    return _PendingSignal(
        pending_id=str(payload["pending_id"]),
        signal_id=str(payload["signal_id"]),
        signal_reason=str(payload.get("signal_reason") or ""),
        symbol=str(payload["symbol"]),
        contract=str(payload["contract"]),
        interval_minutes=int(payload["interval_minutes"]),
        direction=direction,
        signal_ts=_comparable_ts(datetime.fromisoformat(str(payload["signal_ts"]))),
        signal_bar_close=Decimal(str(payload["signal_bar_close"])),
        atr14_at_signal=(
            Decimal(str(payload["atr14_at_signal"]))
            if payload.get("atr14_at_signal") not in (None, "")
            else None
        ),
        gap_atr_mult=_positive_decimal(payload.get("gap_atr_mult"))
        or DEFAULT_GAP_ATR_MULT,
        gap_pct=_positive_decimal(payload.get("gap_pct")) or DEFAULT_GAP_PCT,
        stop_loss=(
            Decimal(str(payload["stop_loss"]))
            if payload.get("stop_loss") not in (None, "")
            else None
        ),
        take_profit=(
            Decimal(str(payload["take_profit"]))
            if payload.get("take_profit") not in (None, "")
            else None
        ),
        trailing_mode=str(payload.get("trailing_mode") or "NONE"),
        trail_distance=(
            Decimal(str(payload["trail_distance"]))
            if payload.get("trail_distance") not in (None, "")
            else None
        ),
        intent_hint=str(payload.get("intent_hint") or "UNKNOWN").strip().upper(),
        account_id=int(payload["account_id"]) if payload.get("account_id") else None,
        strategy_version_pk=(
            int(payload["strategy_version_pk"])
            if payload.get("strategy_version_pk")
            else None
        ),
        status=str(payload.get("status") or "PENDING"),
        created_at=_optional_datetime(payload.get("created_at")),
        expires_at=_optional_datetime(payload.get("expires_at")),
    )


@dataclass
class _LocalProtection:
    """回测/影子模式下的本地保护单（不落 PG）。"""

    parent_id: str
    instance_id: str
    contract: str
    symbol: str
    direction: Direction
    quantity: Decimal
    kind: str
    trigger: Decimal | None
    trailing_mode: str = "NONE"
    trail_distance: Decimal | None = None
    trail_reference: Decimal | None = None


class StrategyRuntimeError(Exception):
    """策略运行异常（supervisor 记录并进入恢复/重试）。"""


def _minutes(interval: str) -> int:
    if interval == "day":
        return 1440
    if interval.endswith("h"):
        return int(interval[:-1]) * 60
    return int(interval.removesuffix("m"))


def _interval_name(minutes: int) -> str:
    # 与 STRATEGY_PLAN/Parquet 周期标签一致（60m/4h/day）；返回 "1h" 会让
    # ``ctx.history(symbol, ctx.interval)`` 与 "60m" 订阅不匹配。
    if minutes == 1440:
        return "day"
    if minutes == 240:
        return "4h"
    return f"{minutes}m"


class StrategyRuntime:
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
        execution_interval_minutes: int | None = None,
        order_price_type: PriceType = PriceType.LIMIT,
        pending: Iterable[Mapping[str, Any]] | None = None,
        gap_limits: Mapping[str, Mapping[str, Any]] | None = None,
        runtime_account_id: int | None = None,
        draining: bool = False,
        cost_model: CostModel | None = None,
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
        self.pipeline = SignalPipeline(RiskEngine(), self.order_port, self.instruments)

        self.bars: dict[tuple[str, int], list[Bar]] = {
            key: [] for key in self.subscriptions
        }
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
        self._indicator_states: dict[
            tuple[str, str, str, tuple[tuple[str, str], ...]], dict[str, object]
        ] = {}
        self._indicator_prev: dict[
            tuple[str, str, str, tuple[tuple[str, str], ...]], Decimal
        ] = {}
        self._indicator_cache: dict[
            tuple[str, str, str, tuple[tuple[str, str], ...]], IndicatorValue
        ] = {}
        # B-6：换月裁决缓存（最近一根已收信号 bar 的结论，只读不重算）。
        # 实例状态：恢复持仓（restore_positions）时初始化为缺失——换月走
        # fail-closed CLOSE_ONLY + P1，禁止臆测 HOLD。
        self._verdict_seq: dict[str, int] = {}
        self._last_verdict: dict[str, RollVerdict] = {}
        self.risk_per_trade_pct = Decimal(risk_per_trade_pct)
        self.stop_multiplier = Decimal(stop_multiplier)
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
        self.load_pending(pending or [])

    # ---- 恢复/启动 ----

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
        except Exception as exc:  # noqa: BLE001 - 用户代码异常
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
        if (
            last_bar is not None
            and last_bar.final is True
            and not self._is_duplicate_final(last_bar)
        ):
            self.final_watermarks[
                (last_bar.symbol, last_bar.interval_minutes)
            ] = last_bar.ts
            outcomes = self._call_strategy(last_bar)
        self.recovering = False
        return outcomes

    def stop(self) -> None:
        ctx = self._context(self._start_bar())
        try:
            self.strategy.on_stop(ctx)
        except Exception as exc:  # noqa: BLE001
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
        """交易日切换：实例与 broker 的今仓同时转昨仓（CODE 回测成本口径）。"""
        for position in self.instance.positions.values():
            position.roll_new_year()
        if self.broker is not None:
            self.broker.roll_positions_to_new_day()

    def on_bar(self, bar: Bar) -> list[SignalOutcome]:
        key = (bar.symbol, bar.interval_minutes)
        if key not in self.subscriptions:
            return []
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
            self.portfolio.equity = self.broker.equity(self._last_prices)
            self.portfolio.update_peak()
            self._process_protections(bar)
        self.last_bar_ts = bar.ts
        return outcomes

    def on_signal_bar(
        self, bar: Bar, *, raw_bar: Bar | None = None
    ) -> list[SignalOutcome]:
        """回测多周期：信号 bar 收盘 → 只产意图/报单，不立刻撮合。

        ``raw_bar`` 是同一信号 bar 的未复权形态，供内置适配器做 raw sizing/
        换月取价；CODE 内核只需要后复权信号 bar，故忽略该参数（A2）。
        """
        del raw_bar
        key = (bar.symbol, bar.interval_minutes)
        if key not in self.subscriptions:
            return []
        bar = self._normalize_contract(bar)
        self._maybe_roll_trading_day(bar.ts)
        self._append(bar)
        # 回测多周期由引擎在下一根 open 撮合，不进入实盘 PENDING 语义。
        outcomes = self._call_strategy(bar, park_untradable=False)
        # B-6：on_signal_bar 后更新换月裁决缓存（不重放 on_bar、只读既有
        # 结论，INV-B6-2）；恢复路径走 _call_strategy 直调，不经过此处，
        # 恢复持仓的裁决保持缺失 → fail-closed。
        self._update_roll_verdict(bar, outcomes)
        self.last_bar_ts = bar.ts
        return outcomes

    def _update_roll_verdict(
        self, bar: Bar, outcomes: list[SignalOutcome]
    ) -> None:
        """B-6：按本根已收信号 bar 的结论更新该品种裁决缓存。

        推导与内置 engine 同构：EXECUTED 平仓（信号方向与持仓反向）→ FLAT；
        EXECUTED 开仓 → HOLD(信号方向)；无 EXECUTED 回退持仓——有仓
        HOLD(持仓方向)，空仓 FLAT。缓存只存动作/方向/时点，无价格字段。
        """
        symbol = bar.symbol
        seq = self._verdict_seq.get(symbol, 0) + 1
        self._verdict_seq[symbol] = seq
        ts = bar.ts + timedelta(minutes=bar.interval_minutes)
        executed = [
            outcome for outcome in outcomes if outcome.status == "EXECUTED"
        ]
        if executed:
            last = executed[-1]
            position = self._symbol_position(symbol)
            if position is not None and position.direction is not last.signal.direction:
                self._last_verdict[symbol] = RollVerdict("FLAT", None, ts, seq)
                return
            self._last_verdict[symbol] = RollVerdict(
                "HOLD", last.signal.direction, ts, seq
            )
            return
        position = self._symbol_position(symbol)
        if position is not None:
            self._last_verdict[symbol] = RollVerdict(
                "HOLD", position.direction, ts, seq
            )
            return
        self._last_verdict[symbol] = RollVerdict("FLAT", None, ts, seq)

    def _symbol_position(self, symbol: str) -> Position | None:
        """该品种当前的实例持仓（合约归属按 is_contract_of 判定，取第一个）。"""
        for position in self.instance.open_positions():
            if is_contract_of(symbol, position.contract):
                return position
        return None

    def roll_position(self, event: RollEvent) -> RollPositionResult:
        """按换月事件条件换月（仅 BACKTEST/BacktestBroker）。

        event: RollEvent（避免 application 反向依赖 roll 类型时用鸭子类型）。

        B-6：先读最近一根已收信号 bar 的裁决缓存——HOLD 且与持仓同向 →
        平旧开新（原子换月，零空窗）；平仓/反向/裁决缺失/超时 → 只平旧
        （CLOSE_ONLY），等下一信号 bar 重开，本轮不再重试开新。恢复持仓
        场景裁决缺失 → fail-closed + P1 风险事件。实盘 RollExecutor 不经
        此路径，保持无条件移仓（设计 §Q4）。
        """
        if self.broker is None or self.external_fills:
            return RollPositionResult()
        symbol = event.symbol
        old_contract = event.old_contract
        new_contract = event.new_contract
        anchor = EventRollPriceAnchor(
            event_old_price=event.old_price,
            event_new_price=event.new_price,
        )
        old_price = Price(anchor.old_price)
        new_price = Price(anchor.new_price)
        ts = event.ts
        # B-4（设计 §4）：成交前 dry-resolve，目标合约非法/无元数据时两腿一笔不下。
        if not new_contract or not is_contract_of(symbol, new_contract):
            raise StrategyRuntimeError(
                f"换月目标合约非法 {symbol}: {old_contract}->{new_contract}"
            )
        try:
            get_instrument(symbol, contract=_aligned_contract(symbol, new_contract))
        except KeyError as exc:
            raise StrategyRuntimeError(
                f"换月目标合约无法解析品种元数据 {symbol} {new_contract}: {exc}"
            ) from exc
        # B-6：换月前问一次裁决（缺失/超时 fail-closed，INV-B6-3）。
        verdict = self._last_verdict.get(symbol)
        lag = (
            self._verdict_seq.get(symbol, 0) - verdict.seq
            if verdict is not None
            else 0
        )
        handled = 0
        close_only = False
        reason = ""
        missing_recorded = False
        old_key = _contract_key(old_contract)
        new_key = _contract_key(new_contract)
        self.broker.cancel_pending(symbol)
        for position in list(self.instance.open_positions()):
            # 归一化比较，而不是原始字符串：事件侧 CZCE 大写(TA501)、
            # 持仓/行情侧归一后小写(ta501)。只靠 is_contract_of 不够，
            # 因为它不解决 old/new 的大小写差异。
            if _contract_key(position.contract) != old_key or not is_contract_of(
                symbol, position.contract
            ):
                continue
            branch_close_only = True
            branch_reason = "VERDICT_MISSING"
            if verdict is None:
                pass
            elif lag > ROLL_VERDICT_MAX_LAG:
                branch_reason = "VERDICT_STALE"
            elif verdict.action == "HOLD" and verdict.direction is position.direction:
                branch_close_only = False
                branch_reason = ""
            else:
                branch_reason = "SIGNAL_EXIT"
            qty = position.quantity
            stamp = f"{symbol}-{ts.strftime('%Y%m%d%H%M')}"
            close_leg = RollLeg(
                contract=position.contract,  # 持仓精确键，确保平的是同一桶
                direction=position.direction.opposite,
                offset=Offset.CLOSE,
                quantity=qty,
                price=anchor.old_price,
                order_id=f"{ROLL_CLOSE_ORDER_PREFIX}{stamp}",
                idempotency_key=f"roll-close:{stamp}",
            )
            # CLOSE_ONLY 不开新腿：价格口径不变（平旧 = 事件旧价），等下一
            # 信号 bar 以新合约重开；本轮换月不再重试开新。
            open_legs = (
                ()
                if branch_close_only
                else (
                    RollLeg(
                        # 内部身份键（小写），与后续 bar 的归一结果、持仓桶一致。
                        contract=new_key,
                        direction=position.direction,
                        offset=Offset.OPEN,
                        quantity=qty,
                        price=anchor.new_price,
                        order_id=f"{ROLL_OPEN_ORDER_PREFIX}{stamp}",
                        idempotency_key=f"roll-open:{stamp}",
                    ),
                )
            )
            plan = RollExecutionPlan(
                symbol=symbol,
                exec_ts=ts,
                close_legs=(close_leg,),
                open_legs=open_legs,
                close_only=branch_close_only,
                reason=branch_reason or None,
            )
            orders = RollExecutor.execute(plan, self.instance_id, self.broker, ts)
            self._apply_fills(orders)
            if branch_close_only:
                snapshot = (
                    f"verdict={verdict.action if verdict else None}/"
                    f"{verdict.direction.value if verdict and verdict.direction else None}/"
                    f"{verdict.ts.isoformat() if verdict and verdict.ts else None}"
                )
                self.log(
                    f"换月只平旧 {old_contract}->{new_contract} qty={qty} "
                    f"reason={branch_reason} old={old_price} {snapshot}",
                    "WARNING",
                    ts,
                )
                self.observations.append(
                    {
                        "rule": ROLL_CLOSE_ONLY_EVENT,
                        "severity": "INFO",
                        "detail": {
                            "symbol": symbol,
                            "old_contract": old_contract,
                            "new_contract": new_contract,
                            "reason": branch_reason,
                            "verdict_action": verdict.action if verdict else None,
                            "verdict_direction": (
                                verdict.direction.value
                                if verdict and verdict.direction
                                else None
                            ),
                            "verdict_ts": (
                                verdict.ts.isoformat()
                                if verdict and verdict.ts
                                else None
                            ),
                            "ts": ts.isoformat(),
                        },
                    }
                )
                if (
                    (verdict is None or lag > ROLL_VERDICT_MAX_LAG)
                    and not missing_recorded
                ):
                    missing_recorded = True
                    self.observations.append(
                        {
                            "rule": RISK_ROLL_VERDICT_MISSING,
                            "severity": RiskSeverity.HIGH,
                            "detail": {
                                "symbol": symbol,
                                "old_contract": old_contract,
                                "new_contract": new_contract,
                                "reason": branch_reason,
                                "ts": ts.isoformat(),
                            },
                        }
                    )
            else:
                self.log(
                    f"换月 {old_contract}->{new_contract} qty={qty} "
                    f"old={old_price} new={new_price} gap={new_price - old_price}",
                    "WARNING",
                    ts,
                )
            handled += 1
            close_only = close_only or branch_close_only
            reason = branch_reason or reason
        if handled:
            # 状态迁移只在一个点写一次：多持仓（异常场景）也不允许半更新。
            # CLOSE_ONLY 同样完整刷新 B-4 五项状态——旧合约平掉后 instruments
            # 的合约归属仍更新为新主力，供后续信号 bar 解析新合约。
            self._apply_roll_state(symbol, old_contract, new_contract, new_price, ts)
        self.portfolio.equity = self.broker.equity(self._last_prices)
        self.portfolio.update_peak()
        return RollPositionResult(
            handled=handled,
            close_only=close_only,
            reason=reason,
            verdict_action=verdict.action if verdict else None,
            verdict_direction=(
                verdict.direction.value
                if verdict is not None and verdict.direction is not None
                else None
            ),
            verdict_ts=(
                verdict.ts.isoformat()
                if verdict is not None and verdict.ts is not None
                else None
            ),
        )

    def _sync_instrument(self, symbol: str, contract: str) -> Instrument:
        """把品种元数据指向指定合约（instruments 与 pipeline 共用同一对象）。

        两处若各自 new 一个 Instrument 就会分叉：``_normalize_contract`` 读
        ``instruments[symbol]``，SignalPipeline 读 ``_instruments[symbol]``，
        bar.contract 非法时 pipeline 会把归一结果二次回退到旧合约。
        """
        instrument = get_instrument(symbol, contract=_aligned_contract(symbol, contract))
        self.instruments[symbol] = instrument
        self.pipeline._instruments[symbol] = instrument  # noqa: SLF001 - pipeline 共享同一对象
        return instrument

    def _has_open_contract(self, contract: str) -> bool:
        """是否存在该合约的非平仓位（大小写不敏感）。"""
        key = _contract_key(contract)
        return any(
            _contract_key(position.contract) == key
            for position in self.instance.open_positions()
        )

    def _apply_roll_state(
        self,
        symbol: str,
        old_contract: str,
        new_contract: str,
        new_price: Price,
        ts: datetime,
    ) -> None:
        """换月两腿成交后的原子状态迁移（设计 §2，INV-B4-1/2/5）。

        5 项一次写完：① 品种合约→新合约；② pipeline 同对象同步；③ 新合约
        反查表；④ 新合约活价；⑤ 条件删除旧合约活价（旧合约仍有活仓则保留，
        否则 equity 静默漏算）。任一缺失都会让 equity 回退旧价或 CLOSE 指向
        旧合约，故禁止在这里做「部分更新」。
        """
        self._sync_instrument(symbol, new_contract)
        new_key = _contract_key(new_contract)
        self._contract_symbols[new_key] = symbol
        self._last_prices[new_key] = new_price
        old_key = _contract_key(old_contract)
        if self._has_open_contract(old_contract):
            self.log(
                f"换月后 {old_contract} 仍有持仓，保留旧合约活价 {old_key}",
                "WARNING",
                ts,
            )
            self.observations.append(
                {
                    "rule": RISK_ROLL_OLD_PRICE_RETAINED,
                    "severity": RiskSeverity.HIGH,
                    "detail": {
                        "symbol": symbol,
                        "old_contract": old_contract,
                        "new_contract": new_contract,
                        "ts": ts.isoformat(),
                    },
                }
            )
            return
        # 只删身份键一个形态（P2）：活价写入侧已全部归一，保留 raw 形态
        # 的例外会让 TA505/ta505 出现「删了一个、留了一个」的假删除。
        self._last_prices.pop(old_key, None)

    def on_execution_bar(self, bar: Bar) -> None:
        """回测多周期：执行 bar 收盘 → 先撮合上一事件挂单，再记账。"""
        bar = self._normalize_contract(bar)
        self._append(bar)
        if not self.external_fills and self.broker is not None:
            filled = self.broker.on_bar(bar)
            self._apply_fills(filled)
            self.portfolio.equity = self.broker.equity(self._last_prices)
            self.portfolio.update_peak()
            self._process_protections(bar)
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

    # ---- Context API ----

    def history(self, symbol: str, minutes: int, n: int) -> list[Bar]:
        bars = self.bars.get((symbol, minutes), [])
        return bars[-n:] if n > 0 else list(bars)

    def position(self, symbol: str) -> PositionView | None:
        candidates = [
            position
            for position in self.instance.open_positions()
            if self._symbol_of(position.contract) == symbol
        ]
        if not candidates:
            return None
        if len(candidates) == 1:
            return position_view(candidates[0], symbol)
        quantity = sum((Decimal(p.quantity) for p in candidates), ZERO)
        if quantity <= 0:
            return None
        avg = (
            sum((Decimal(p.avg_price or 0) * Decimal(p.quantity) for p in candidates), ZERO)
            / quantity
        )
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
            position_view(position, self._symbol_of(position.contract))
            for position in self.instance.open_positions()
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
            f"{symbol}|{minutes}": ts.isoformat()
            for (symbol, minutes), ts in self.final_watermarks.items()
        }
        return state

    def drain_observations(self) -> list[dict[str, Any]]:
        """取走协议/重复观测事件（父进程写 risk_events 后清空）。"""
        observations = self.observations
        self.observations = []
        return observations

    # ---- 内部 ----

    def _cached_same_ts(self, bar: Bar) -> Bar | None:
        """在历史尾部查找同 ts 的已缓存 bar（final 冲突检测用）。"""
        bars = self.bars.get((bar.symbol, bar.interval_minutes), [])
        for item in reversed(bars[-3:]):
            if _comparable_ts(item.ts) == _comparable_ts(bar.ts):
                return item
        return None

    def _is_duplicate_final(self, bar: Bar) -> bool:
        """该 final ts 是否已被决策（水位内）——是则不得再次调用策略。"""
        key = (bar.symbol, bar.interval_minutes)
        watermark = self.final_watermarks.get(key)
        if watermark is None:
            return False
        if _comparable_ts(bar.ts) > _comparable_ts(watermark):
            return False
        cached = self._cached_same_ts(bar)
        if cached is not None and not _same_bar_values(cached, bar):
            self._observe_final_conflict(cached, bar)
        return True

    def _observe_missing_final(self, bar: Bar) -> None:
        """缺 final 字段首次出现：写 P1 观测 + ERROR 日志（避免静默停摆）。"""
        key = (RISK_BAR_MISSING_FINAL, bar.symbol, str(bar.interval_minutes))
        if key in self._observed_keys:
            return
        self._observed_keys.add(key)
        self.log(
            f"实时 bar 缺少 final 字段，按非终态处理（不决策）："
            f"{bar.symbol} {bar.interval_minutes}m ts={bar.ts.isoformat()}",
            "ERROR",
            bar.ts,
        )
        self.observations.append(
            {
                "rule": RISK_BAR_MISSING_FINAL,
                "severity": RiskSeverity.HIGH,
                "detail": {
                    "symbol": bar.symbol,
                    "interval_minutes": bar.interval_minutes,
                    "ts": bar.ts.isoformat(),
                },
            }
        )

    def _observe_provisional_final(self, bar: Bar) -> None:
        """tick 兜底 provisional final：跳过决策并留观测（每品种每日一次）。"""
        key = (
            RISK_BAR_PROVISIONAL_FINAL,
            bar.symbol,
            str(bar.interval_minutes),
            bar.ts.date().isoformat(),
        )
        if key in self._observed_keys:
            return
        self._observed_keys.add(key)
        self.log(
            f"收到 tick 兜底 provisional final，等待 TQ 定稿后再决策："
            f"{bar.symbol} {bar.interval_minutes}m ts={bar.ts.isoformat()}",
            "INFO",
            bar.ts,
        )
        self.observations.append(
            {
                "rule": RISK_BAR_PROVISIONAL_FINAL,
                "severity": RiskSeverity.MEDIUM,
                "detail": {
                    "symbol": bar.symbol,
                    "interval_minutes": bar.interval_minutes,
                    "ts": bar.ts.isoformat(),
                },
            }
        )

    def _observe_final_conflict(self, cached: Bar, incoming: Bar) -> None:
        """同 ts final 内容不同：保留首个决策并写 P1 风险事件（不得二次决策）。"""
        key = (
            RISK_BAR_FINAL_CONFLICT,
            incoming.symbol,
            str(incoming.interval_minutes),
            _comparable_ts(incoming.ts).isoformat(),
        )
        if key in self._observed_keys:
            return
        self._observed_keys.add(key)
        existing = {
            "open": str(cached.open),
            "high": str(cached.high),
            "low": str(cached.low),
            "close": str(cached.close),
            "volume": str(cached.volume),
            "open_interest": str(cached.open_interest),
        }
        current = {
            "open": str(incoming.open),
            "high": str(incoming.high),
            "low": str(incoming.low),
            "close": str(incoming.close),
            "volume": str(incoming.volume),
            "open_interest": str(incoming.open_interest),
        }
        self.log(
            f"同一 ts 的 final 内容不一致，保留首个决策："
            f"{incoming.symbol} {incoming.interval_minutes}m "
            f"ts={incoming.ts.isoformat()} existing={existing} incoming={current}",
            "ERROR",
            incoming.ts,
        )
        self.observations.append(
            {
                "rule": RISK_BAR_FINAL_CONFLICT,
                "severity": RiskSeverity.HIGH,
                "detail": {
                    "symbol": incoming.symbol,
                    "interval_minutes": incoming.interval_minutes,
                    "ts": incoming.ts.isoformat(),
                    "existing": existing,
                    "incoming": current,
                },
            }
        )

    def _call_strategy(
        self,
        bar: Bar,
        *,
        suppress: Iterable[tuple[str, Direction]] = (),
        park_untradable: bool = True,
    ) -> list[SignalOutcome]:
        """调用策略并逐条处理信号。

        - ``park_untradable``：final 时刻不可交易时冻结为 PENDING（A1-6b）；
          回测多周期（``on_signal_bar``）传 False，保持既有撮合语义。
        - ``suppress``：本根 bar 刚执行过的 (contract, direction)，对应新信号
          标记 IGNORED，避免「在途未成交 + 本地持仓为空」双开（§1A.6 步骤 14）。
        """
        ctx = self._context(bar)
        try:
            self.strategy.on_bar(ctx, bar)
        except Exception as exc:  # noqa: BLE001
            raise StrategyRuntimeError(f"on_bar 异常：{type(exc).__name__}: {exc}") from exc
        suppressed = list(suppress)
        outcomes: list[SignalOutcome] = []
        for signal in self._signals_from_actions(ctx.actions, bar):
            contract = self._order_contract(signal, bar)
            if any(
                signal.direction is direction and contract == pending_contract
                for pending_contract, direction in suppressed
            ):
                outcomes.append(
                    SignalOutcome(signal, "IGNORED", "PENDING_ALREADY_EXECUTED")
                )
                continue
            if self.draining:
                # W-MA-D/INV-MA-11：DRAINING 只允许平仓，不 park 新 PENDING。
                intent = self._net_intent(
                    signal.direction, signal.symbol, contract, Decimal(bar.close)
                )
                if intent != "CLOSE":
                    self.log(
                        f"DRAINING 实例忽略新开仓/加仓信号 {signal.symbol} {contract} "
                        f"direction={signal.direction.value} intent={intent}",
                        "WARNING",
                        bar.ts,
                    )
                    outcomes.append(
                        SignalOutcome(signal, "IGNORED", "DRAINING_NO_NEW_OPEN")
                    )
                    continue
            if park_untradable and not self._is_tradable_moment(signal.symbol, bar):
                self._park_signal(bar, signal, contract)
                continue
            atr = self._atr(signal.symbol, bar.interval_minutes)
            outcome = self.pipeline.process(
                signal,
                self.portfolio,
                {bar.symbol: bar},
                risk_per_trade_pct=self.risk_per_trade_pct,
                stop_multiplier=self.stop_multiplier,
                atr=atr,
                price_type=self.order_price_type,
            )
            outcomes.append(outcome)
        return outcomes

    def _signals_from_actions(
        self, actions: list[IntentAction], bar: Bar
    ) -> list[Signal]:
        """SDK 声明动作 → 回测 Signal。

        回测沿用既有 ``SignalPipeline`` 仓位/风控口径（ATR × stop_multiplier）；
        ``lots`` 不直接改写手数，``stop_loss`` /
        ``take_profit`` 继续透传为成交后的本地保护单。恢复模式只允许平仓。
        """
        signals: list[Signal] = []
        for action in actions:
            if action.action == "OPEN":
                if action.error:
                    self.log(
                        f"回测忽略非法开仓动作 {action.symbol}: {action.error}",
                        "WARNING",
                        bar.ts,
                    )
                    continue
                direction = Direction(str(action.direction))
                if self.recovering:
                    self.log(
                        f"恢复模式忽略 {action.symbol} {direction.value} 信号",
                        "WARNING",
                        bar.ts,
                    )
                    continue
                signals.append(
                    Signal(
                        instance_id=self.instance_id,
                        symbol=action.symbol,
                        direction=direction,
                        ts=bar.ts,
                        reason=action.reason or f"user-{direction.value.lower()}",
                        stop_loss=action.stop_loss,
                        take_profit=action.take_profit,
                        trailing_mode="NONE",
                    )
                )
            elif action.action == "CLOSE":
                position = self.position(action.symbol)
                if position is None or position.is_flat:
                    continue
                direction = position.direction.opposite
                signals.append(
                    Signal(
                        instance_id=self.instance_id,
                        symbol=action.symbol,
                        direction=direction,
                        ts=bar.ts,
                        reason=action.reason or f"user-{direction.value.lower()}",
                    )
                )
            elif action.action == "CANCEL":
                self._cancel_pending_action(action, bar)
            elif action.action == "PROTECTIVE_UPDATE":
                # 回测本地保护单不支持策略侧改价/改量（与实盘父进程 DB 路径
                # 不同源）；显式留日志，不静默伪装成功。
                self.log(
                    f"回测不支持策略更新保护单，忽略 {action.symbol} "
                    f"{action.kind or ''}".strip(),
                    "WARNING",
                    bar.ts,
                )
        return signals

    def _cancel_pending_action(self, action: IntentAction, bar: Bar) -> None:
        """SDK ``cancel``：回测/影子镜像内只取消本品种 PENDING 信号。

        回测多周期引擎不 park（下一根执行 bar 直接撮合），通常无 PENDING；
        SIM 影子路径若仍挂起，这里按 ``intent_id`` 精确匹配并置 CANCELLED。
        """
        targets = [
            pending
            for pending in self.pending.values()
            if pending.status == "PENDING"
            and pending.symbol == action.symbol
            and (
                action.intent_id is None
                or action.intent_id in {pending.pending_id, pending.signal_id}
            )
        ]
        if not targets:
            self.log(
                f"回测内无可取消的 PENDING intent：{action.symbol}",
                "WARNING",
                bar.ts,
            )
            return
        for pending in targets:
            self.pending.pop(pending.pending_id, None)
            self._pending_ops.append(
                {
                    "op": "transition",
                    "pending_id": pending.pending_id,
                    "status": "CANCELLED",
                    "reason": action.reason or "ACTION_CANCEL",
                }
            )
        self.log(
            f"回测取消 PENDING {action.symbol} x{len(targets)}",
            "INFO",
            bar.ts,
        )

    # ---- PENDING（F-82 A1-6b）----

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

    def _order_contract(self, signal: Signal, bar: Bar) -> str:
        """信号对应的可下单合约（bar 来源合约优先，否则注册表主力）。"""
        if is_contract_of(signal.symbol, bar.contract):
            return _contract_key(bar.contract)
        instrument = self.instruments.get(signal.symbol)
        return (
            _contract_key(instrument.contract)
            if instrument is not None
            else _contract_key(bar.contract)
        )

    def _is_tradable_moment(self, symbol: str, bar: Bar) -> bool:
        """信号 bar 定稿时刻是否可下单（§1A.5：半开区间、naive 本地时间）。"""
        moment = _comparable_ts(bar.ts) + timedelta(minutes=bar.interval_minutes)
        return is_tradable(symbol, moment)

    def _park_signal(self, bar: Bar, signal: Signal, contract: str) -> None:
        """final 且不可交易 → 冻结为 PENDING（不调 pipeline、不下单）。

        6c 多 PENDING 语义（INV-82-16）：
        - 同实例同品种同合约同向：保留最早一条，新信号只留观测（D-82-8 A）；
        - 反向：旧 PENDING 置 ``SUPERSEDED``，新记录独立插入，净敞口意图唯一；
        - 换月（不同 contract）：不合并，新合约独立挂起（旧合约执行时再作废）。

        新快照必须**先校验**（close 有效）：坏 bar 不得先作废旧意图再丢弃
        新意图，否则会凭空丢失净敞口。
        """
        signal_bar_close = Decimal(bar.close)
        if not signal_bar_close.is_finite() or signal_bar_close <= ZERO:
            self.log(
                f"不可交易信号价格无效，未挂起 {signal.symbol} close={bar.close}",
                "ERROR",
                bar.ts,
            )
            return
        if any(item.signal_id == signal.signal_id for item in self.pending.values()):
            detail = {
                "symbol": signal.symbol,
                "contract": contract,
                "direction": signal.direction.value,
                "signal_id": signal.signal_id,
                "ts": signal.ts.isoformat(),
                "rule": "同一 signal_id 重复挂起，忽略",
            }
            self.observations.append(
                {"rule": RISK_PENDING_MERGED, "severity": RiskSeverity.MEDIUM, "detail": detail}
            )
            self.log(
                f"重复 PENDING 信号已忽略 {signal.symbol} {contract} "
                f"signal_id={signal.signal_id}",
                "WARNING",
                bar.ts,
            )
            return
        same_direction = [
            item
            for item in self.pending.values()
            if item.symbol == signal.symbol
            and item.contract == contract
            and item.direction is signal.direction
            and item.status == "PENDING"
        ]
        if same_direction:
            kept = min(
                same_direction,
                key=lambda item: (_comparable_ts(item.signal_ts), item.pending_id),
            )
            detail = {
                "symbol": signal.symbol,
                "contract": contract,
                "direction": signal.direction.value,
                "signal_id": signal.signal_id,
                "ts": signal.ts.isoformat(),
                "kept_pending_id": kept.pending_id,
                "kept_signal_id": kept.signal_id,
                "rule": "同向同合约合并，保留最早",
            }
            self.observations.append(
                {"rule": RISK_PENDING_MERGED, "severity": RiskSeverity.MEDIUM, "detail": detail}
            )
            self.log(
                f"同向 PENDING 已存在，合并忽略新信号 {signal.symbol} {contract} "
                f"{signal.direction.value} ts={signal.ts.isoformat()} "
                f"kept={kept.pending_id}",
                "WARNING",
                bar.ts,
            )
            return
        # 反向替代：旧 PENDING 在同一父进程事务内先 SUPERSEDED，再插入新记录。
        for item in list(self.pending.values()):
            if (
                item.symbol == signal.symbol
                and item.contract == contract
                and item.direction is not signal.direction
                and item.status == "PENDING"
            ):
                self.pending.pop(item.pending_id, None)
                self._pending_ops.append(
                    {
                        "op": "transition",
                        "pending_id": item.pending_id,
                        "status": "SUPERSEDED",
                        "reason": f"反向新信号替代 signal_id={signal.signal_id}",
                        "risk_rule": RISK_PENDING_SUPERSEDED,
                        "risk": {
                            "rule": RISK_PENDING_SUPERSEDED,
                            "severity": RiskSeverity.MEDIUM,
                            "detail": {
                                "pending_id": item.pending_id,
                                "signal_id": item.signal_id,
                                "symbol": item.symbol,
                                "contract": item.contract,
                                "direction": item.direction.value,
                                "new_signal_id": signal.signal_id,
                                "new_direction": signal.direction.value,
                            },
                        },
                    }
                )
                self.log(
                    f"反向信号替代旧 PENDING {item.pending_id} → {signal.signal_id}",
                    "INFO",
                    bar.ts,
                )
        gap_atr_mult, gap_pct = self._gap_thresholds(signal.symbol)
        atr14 = _wilder_atr14(self.bars.get((signal.symbol, bar.interval_minutes), []))
        now = datetime.now()
        pending = _PendingSignal(
            pending_id=f"pnd-{uuid.uuid4().hex[:24]}",
            signal_id=signal.signal_id,
            signal_reason=signal.reason,
            symbol=signal.symbol,
            contract=contract,
            interval_minutes=bar.interval_minutes,
            direction=signal.direction,
            signal_ts=_comparable_ts(signal.ts),
            signal_bar_close=signal_bar_close,
            atr14_at_signal=atr14,
            gap_atr_mult=gap_atr_mult,
            gap_pct=gap_pct,
            stop_loss=signal.stop_loss,
            take_profit=signal.take_profit,
            trailing_mode=signal.trailing_mode,
            trail_distance=signal.trail_distance,
            intent_hint=self._net_intent(signal.direction, signal.symbol, contract, signal_bar_close),
            # INV-82-15：沙箱镜像必须带上运行期账号，否则同进程下一根
            # final 执行时 None != runtime_account_id 会被误判为跨账号。
            account_id=self.runtime_account_id,
            # 6c / D-82-10：与父进程落库口径一致的自然日兜底上限。
            created_at=now,
            expires_at=now + timedelta(days=PENDING_EXPIRY_DAYS),
        )
        self.pending[pending.pending_id] = pending
        self._pending_ops.append({"op": "create", "pending": pending.payload()})
        self.log(
            f"不可交易时段信号转 PENDING {pending.symbol} {pending.contract} "
            f"{pending.direction.value} pending={pending.pending_id} "
            f"atr14={pending.atr14_at_signal} expires_at={pending.expires_at}",
            "INFO",
            bar.ts,
        )

    def _gap_thresholds(self, symbol: str) -> tuple[Decimal, Decimal]:
        """gap 阈值优先级：策略参数 > 品种 gap_limits > 全局默认（§1A.7）。"""
        atr_mult: Decimal | None = None
        pct: Decimal | None = None
        raw = self.params.get(PENDING_GAP_PARAM_KEY)
        if isinstance(raw, Mapping):
            atr_mult = _positive_decimal(raw.get("atr_mult"))
            pct = _positive_decimal(raw.get("pct"))
        limits = self.gap_limits.get(symbol) or {}
        if atr_mult is None:
            atr_mult = _positive_decimal(limits.get("atr_mult"))
        if pct is None:
            pct = _positive_decimal(limits.get("pct"))
        return (
            atr_mult if atr_mult is not None else DEFAULT_GAP_ATR_MULT,
            pct if pct is not None else DEFAULT_GAP_PCT,
        )

    def _net_intent(
        self, direction: Direction, symbol: str, contract: str, price: Decimal
    ) -> str:
        """创建时组合净敞口预判（仅观测；执行时重算）。"""
        net = self.portfolio.net_direction(symbol, {contract: Price(price)})
        if net is None:
            return "OPEN"
        return "CLOSE" if net is not direction else "UNKNOWN"

    def _execute_pending(self, bar: Bar) -> list[SignalOutcome]:
        """下一根 final bar 到达时执行该品种周期最早的 PENDING。

        6c：同合约最多一条活动意图（唯一索引）；换月后可能出现新旧合约各
        一条。本根 bar 对失效/过期/跨账号的候选一律作废，再尝试执行下一条
        仍有效的候选，保证旧合约不会永久阻塞新合约。
        """
        candidates = [
            item
            for item in self.pending.values()
            if item.status == "PENDING"
            and item.symbol == bar.symbol
            and item.interval_minutes == bar.interval_minutes
        ]
        if not candidates:
            return []
        candidates.sort(key=lambda item: (_comparable_ts(item.signal_ts), item.pending_id))
        if _comparable_ts(bar.ts) <= _comparable_ts(candidates[0].signal_ts):
            return []
        moment = _comparable_ts(bar.ts) + timedelta(minutes=bar.interval_minutes)
        if not is_tradable(bar.symbol, moment):
            # 本根 bar 的定稿时刻仍不可交易：保持 PENDING 等下一根（不永久挂起）。
            return []
        outcomes: list[SignalOutcome] = []
        for pending in candidates:
            if _comparable_ts(bar.ts) <= _comparable_ts(pending.signal_ts):
                break
            if self._pending_expired(pending):
                self._expire_pending(pending)
                continue
            if self.draining and not _is_close_intent(pending.intent_hint):
                # 切换时 OPEN/UNKNOWN PENDING 应已被取消；残留记录不得执行。
                self._discard_pending(
                    pending,
                    first_price=None,
                    gap_mode=None,
                    gap_abs=None,
                    gap_ratio=None,
                    risk_rule=RISK_PENDING_DRAINING_OPEN,
                    reason="实例 DRAINING，不执行开仓/加仓意图",
                    detail={
                        "pending_id": pending.pending_id,
                        "signal_id": pending.signal_id,
                        "symbol": pending.symbol,
                        "contract": pending.contract,
                        "direction": pending.direction.value,
                        "intent_hint": pending.intent_hint,
                    },
                )
                continue
            # INV-82-15：快照账号必须与运行期绑定账号一致（停机换账号后重启）。
            # 不一致 → 不下单、写风险事件。
            if pending.account_id != self.runtime_account_id:
                self._discard_pending(
                    pending,
                    first_price=None,
                    gap_mode=None,
                    gap_abs=None,
                    gap_ratio=None,
                    risk_rule=RISK_PENDING_ACCOUNT_MISMATCH,
                    reason="PENDING 快照账号与运行期绑定账号不一致，拒绝跨账号执行",
                    detail={
                        "pending_id": pending.pending_id,
                        "signal_id": pending.signal_id,
                        "symbol": pending.symbol,
                        "contract": pending.contract,
                        "direction": pending.direction.value,
                        "pending_account_id": pending.account_id,
                        "runtime_account_id": self.runtime_account_id,
                    },
                )
                continue
            # 换月：执行 bar 的当前合约已不是创建时快照的合约 → 作废不追单。
            if (
                not is_contract_of(pending.symbol, pending.contract)
                or (
                    bar.contract
                    and pending.contract
                    and _contract_key(bar.contract) != _contract_key(pending.contract)
                )
            ):
                self._discard_pending(
                    pending,
                    first_price=None,
                    gap_mode=None,
                    gap_abs=None,
                    gap_ratio=None,
                    risk_rule=RISK_PENDING_CONTRACT_INVALID,
                    reason="PENDING 合约已失效/换月，不自动追单",
                    detail={
                        "pending_id": pending.pending_id,
                        "signal_id": pending.signal_id,
                        "symbol": pending.symbol,
                        "contract": pending.contract,
                        "direction": pending.direction.value,
                        "bar_contract": bar.contract,
                    },
                )
                continue
            first_price = Decimal(bar.open)
            if not first_price.is_finite() or first_price <= ZERO:
                self.log(
                    f"PENDING 首价无效，保持挂起 {pending.symbol} open={bar.open}",
                    "WARNING",
                    bar.ts,
                )
                return outcomes
            outcome = self._execute_pending_signal(pending, bar, first_price)
            if outcome is not None:
                outcomes.append(outcome)
                return outcomes
        return outcomes

    def _pending_expired(self, pending: _PendingSignal) -> bool:
        """6c / D-82-10：镜像带 expires_at 且已到期 → 不执行。"""
        if pending.expires_at is None:
            return False
        return datetime.now() >= _comparable_ts(pending.expires_at)

    def _expire_pending(self, pending: _PendingSignal) -> None:
        """沙箱侧过期作废：父进程按 DB 状态机落 EXPIRED + 风险事件。"""
        self.pending.pop(pending.pending_id, None)
        self._pending_ops.append(
            {
                "op": "transition",
                "pending_id": pending.pending_id,
                "status": "EXPIRED",
                "reason": "超过 expires_at 未获得可执行首价，不执行（D-82-10）",
                "risk_rule": RISK_PENDING_EXPIRED,
                "risk": {
                    "rule": RISK_PENDING_EXPIRED,
                    "severity": RiskSeverity.MEDIUM,
                    "detail": {
                        "pending_id": pending.pending_id,
                        "signal_id": pending.signal_id,
                        "symbol": pending.symbol,
                        "contract": pending.contract,
                        "direction": pending.direction.value,
                        "expires_at": (
                            pending.expires_at.isoformat()
                            if pending.expires_at is not None
                            else None
                        ),
                    },
                },
            }
        )
        self.log(
            f"{RISK_PENDING_EXPIRED}：PENDING 已过期 pending={pending.pending_id}",
            "WARNING",
        )

    def _execute_pending_signal(
        self, pending: _PendingSignal, bar: Bar, first_price: Decimal
    ) -> SignalOutcome | None:
        gap_mode, gap_abs, gap_ratio, threshold, exceeded = self._gap_decision(
            pending, first_price
        )
        intent = self._net_intent(pending.direction, pending.symbol, pending.contract, first_price)
        detail = {
            "pending_id": pending.pending_id,
            "signal_id": pending.signal_id,
            "symbol": pending.symbol,
            "contract": pending.contract,
            "direction": pending.direction.value,
            "signal_ts": pending.signal_ts.isoformat(),
            "signal_bar_close": str(pending.signal_bar_close),
            "first_price": str(first_price),
            "atr14_at_signal": (
                str(pending.atr14_at_signal)
                if pending.atr14_at_signal is not None
                else None
            ),
            "gap_abs": str(gap_abs),
            "gap_ratio": str(gap_ratio),
            "gap_mode": gap_mode,
            "threshold": str(threshold),
            "intent": intent,
        }
        # W-MA-D：执行时重算净敞口；DRAINING 下若已变为开仓/加仓则作废。
        if self.draining and intent != "CLOSE":
            self._discard_pending(
                pending,
                first_price=first_price,
                gap_mode=gap_mode,
                gap_abs=gap_abs,
                gap_ratio=gap_ratio,
                risk_rule=RISK_PENDING_DRAINING_OPEN,
                reason="实例 DRAINING，执行时重算意图非减仓",
                detail=detail,
            )
            return None
        # D-82-9 A：实际裁决为平仓时豁免 gap（风控优先，避免该平不平）。
        if intent != "CLOSE" and exceeded:
            rule = (
                RISK_PENDING_GAP_UNVERIFIABLE
                if gap_mode == "UNVERIFIABLE"
                else RISK_PENDING_GAP_EXCEEDED
            )
            reason = (
                "首价/信号价不可用于 gap 判定"
                if gap_mode == "UNVERIFIABLE"
                else f"gap 超阈值 {gap_mode}={threshold}，不重试"
            )
            self._discard_pending(
                pending,
                first_price=first_price,
                gap_mode=gap_mode,
                gap_abs=gap_abs,
                gap_ratio=gap_ratio,
                risk_rule=rule,
                reason=reason,
                detail=detail,
            )
            return None
        if intent != "CLOSE" and not self._stop_valid(pending, first_price):
            detail = {**detail, "stop_loss": str(pending.stop_loss)}
            self._discard_pending(
                pending,
                first_price=first_price,
                gap_mode=gap_mode,
                gap_abs=gap_abs,
                gap_ratio=gap_ratio,
                risk_rule=RISK_PENDING_STOP_INVALID,
                reason="止损价位于首价错误一侧（跳空后止损失效）",
                detail=detail,
            )
            return None

        signal = Signal(
            instance_id=self.instance_id,
            symbol=pending.symbol,
            direction=pending.direction,
            ts=pending.signal_ts,
            reason=pending.signal_reason,
            stop_loss=pending.stop_loss,
            take_profit=pending.take_profit,
            trailing_mode=pending.trailing_mode,
            trail_distance=pending.trail_distance,
        )
        atr = pending.atr14_at_signal
        atr_source = "SNAPSHOT"
        if atr is None or atr <= ZERO:
            # 快照不可得（PCT 模式）：用执行时 ATR 参与 sizing，绝不参与 gap 判定。
            atr = self._atr(pending.symbol, pending.interval_minutes)
            atr_source = "EXECUTION"
        outcome = self.pipeline.process(
            signal,
            self.portfolio,
            {bar.symbol: bar},
            risk_per_trade_pct=self.risk_per_trade_pct,
            stop_multiplier=self.stop_multiplier,
            atr=atr,
            price_type=self.order_price_type,
            price=first_price,
            signal_id=pending.signal_id,
        )
        outcome = replace(outcome, atr_source=atr_source)
        self.pending.pop(pending.pending_id, None)
        if outcome.status == "EXECUTED":
            order_ids = [item for item in (outcome.order_id or "").split(",") if item]
            self._pending_ops.append(
                {
                    "op": "transition",
                    "pending_id": pending.pending_id,
                    "status": "EXECUTING",
                    "first_price": str(first_price),
                    "gap_abs": str(gap_abs),
                    "gap_ratio": str(gap_ratio),
                    "gap_mode": gap_mode,
                    "order_ids": order_ids,
                    "reason": outcome.reason,
                }
            )
            self._executed_pending_this_bar.append((pending.contract, pending.direction))
        else:
            self._pending_ops.append(
                {
                    "op": "transition",
                    "pending_id": pending.pending_id,
                    "status": "REJECTED",
                    "first_price": str(first_price),
                    "gap_abs": str(gap_abs),
                    "gap_ratio": str(gap_ratio),
                    "gap_mode": gap_mode,
                    "reason": f"{outcome.status}: {outcome.reason}",
                    "risk_rule": RISK_PENDING_REJECTED,
                    "risk": {
                        "rule": RISK_PENDING_REJECTED,
                        "severity": RiskSeverity.MEDIUM,
                        "detail": {
                            "pending_id": pending.pending_id,
                            "signal_id": pending.signal_id,
                            "symbol": pending.symbol,
                            "contract": pending.contract,
                            "direction": pending.direction.value,
                            "outcome": outcome.status,
                            "reason": outcome.reason,
                            "first_price": str(first_price),
                        },
                    },
                }
            )
        return outcome

    def _gap_decision(
        self, pending: _PendingSignal, first_price: Decimal
    ) -> tuple[str, Decimal, Decimal, Decimal, bool]:
        """返回 (mode, gap_abs, gap_ratio, threshold, exceeded)。

        严格大于才拒绝；等于阈值放行（§1A.7）。ATR 快照可用只用 ATR；
        否则 PCT fallback；两者都不可判定 → UNVERIFIABLE + exceeded。
        """
        gap_abs = abs(first_price - pending.signal_bar_close)
        close = pending.signal_bar_close
        gap_ratio = gap_abs / close if close > ZERO else Decimal("0")
        atr = pending.atr14_at_signal
        if atr is not None and atr > ZERO:
            threshold = pending.gap_atr_mult * atr
            return ("ATR", gap_abs, gap_ratio, threshold, gap_abs > threshold)
        # 正常创建/落库路径已拒绝 signal_bar_close<=0（_park_signal /
        # normalize_snapshot），这里仅防御人工/历史脏数据；保留 fail-closed
        # 分支，绝不在不可判定时放行下单（INV-82-10）。
        if close <= ZERO or first_price <= ZERO:
            return ("UNVERIFIABLE", gap_abs, gap_ratio, pending.gap_pct, True)
        return ("PCT", gap_abs, gap_ratio, pending.gap_pct, gap_ratio > pending.gap_pct)

    def _stop_valid(self, pending: _PendingSignal, first_price: Decimal) -> bool:
        """跳空后止损必须仍在首价的保护侧（§1A.7 末）。"""
        if pending.stop_loss is None:
            return True
        if pending.direction is Direction.LONG:
            return pending.stop_loss < first_price
        return pending.stop_loss > first_price

    def _discard_pending(
        self,
        pending: _PendingSignal,
        *,
        first_price: Decimal | None,
        gap_mode: str | None,
        gap_abs: Decimal | None,
        gap_ratio: Decimal | None,
        risk_rule: str,
        reason: str,
        detail: dict[str, Any],
    ) -> None:
        """PENDING 作废：不下单、不重试（D-82-11），父进程写风险事件。"""
        self.pending.pop(pending.pending_id, None)
        self._pending_ops.append(
            {
                "op": "transition",
                "pending_id": pending.pending_id,
                "status": "DISCARDED",
                "first_price": str(first_price) if first_price is not None else None,
                "gap_abs": str(gap_abs) if gap_abs is not None else None,
                "gap_ratio": str(gap_ratio) if gap_ratio is not None else None,
                "gap_mode": gap_mode,
                "reason": reason,
                "risk_rule": risk_rule,
                "risk": {"rule": risk_rule, "severity": RiskSeverity.HIGH, "detail": detail},
            }
        )
        self.log(f"{risk_rule}：{reason} pending={pending.pending_id}", "WARNING")

    def _atr(self, symbol: str, minutes: int) -> Decimal:
        bars = self.bars.get((symbol, minutes), [])
        if len(bars) < 2:
            return Decimal("1")
        window = bars[-20:]
        # sizing ATR 必须是真实点数：adj bar（ratio 复权）的 TR 按当根 bar 的
        # adj_factor 折算回 raw（真实价 bar / difference 因子恒 1，逐位不变）。
        ranges = [
            max(
                Decimal(bar.high) - Decimal(bar.low),
                abs(Decimal(bar.high) - Decimal(bar.close)),
                abs(Decimal(bar.low) - Decimal(bar.close)),
            )
            / Decimal(bar.adj_factor)
            for bar in window
        ]
        atr = sum(ranges, ZERO) / Decimal(len(ranges))
        return atr if atr > ZERO else Decimal("1")

    def _context(self, bar: Bar) -> CodeContext:
        """构造 SDK ``CodeContext``（与 CODE 实盘同一公开 API）。

        runtime 只暴露只读视图与声明式动作；用户代码不可写 runtime，也拿不到
        ``self.bars`` / ``self.state`` 等同名可写属性。
        """
        return CodeContext(
            runtime=_BacktestCodeRuntimeView(self),
            bar=bar,
            params=self.params,
            state=dict(self.state),
            recovering=self.recovering,
            now=bar.ts + timedelta(minutes=bar.interval_minutes),
        )

    def _start_bar(self) -> Bar:
        last = self._last_bar()
        if last is not None:
            return last
        key = next(iter(self.subscriptions))
        minutes = key[1]
        return Bar(
            symbol=key[0],
            interval_minutes=minutes,
            ts=datetime.now(),
            open=Price(ZERO),
            high=Price(ZERO),
            low=Price(ZERO),
            close=Price(ZERO),
            volume=Quantity(ZERO),
        )

    def _last_bar(self) -> Bar | None:
        for bars in self.bars.values():
            if bars:
                return bars[-1]
        return None

    def _append(self, bar: Bar) -> None:
        # tick 兜底的 provisional final 不得进入历史（会污染 ATR/信号）；
        # day 缺首根的 partial forming（open 失真）同理只展示，不进历史。
        if bar.provisional or bar.partial:
            return
        key = (bar.symbol, bar.interval_minutes)
        bars = self.bars.setdefault(key, [])
        if bars and bars[-1].ts == bar.ts:
            # F-82：已定稿的 final 不得被迟到的 forming 覆盖（历史/ATR 污染）。
            if bars[-1].final is True and bar.final is not True:
                return
            bars[-1] = bar
        else:
            bars.append(bar)
        if len(bars) > HISTORY_LIMIT:
            del bars[:-HISTORY_LIMIT]
        # INV-ADJ-1：mark-to-market 只吃真实价。回测 CODE 路径的信号 bar 是
        # adj 序列（ratio ×factor / difference +offset），若写入 _last_prices，
        # 权益曲线在信号行会被复权价污染（difference 基线里表现为 +offset×持仓
        # 的整行尖峰）；实盘/live bar 是 raw，行为不变。
        if not bar.adj:
            self._last_prices[bar.symbol] = bar.close
            if bar.contract:
                # B-4：contract 键统一小写，避免 TA/ta 双键（行为不变）。
                self._last_prices[_contract_key(bar.contract)] = bar.close
                if is_contract_of(bar.symbol, bar.contract):
                    # 反查表键也必须是身份键（P2）：raw 大写（TA505）会与
                    # _symbol_of(ta505) 分叉，CZCE 剥数字兜底得到 "ta"≠"TA"。
                    self._contract_symbols[_contract_key(bar.contract)] = bar.symbol

    def _normalize_contract(self, bar: Bar) -> Bar:
        """实时主连 payload 的 contract 不是可下单合约时，换成当前主力。

        tq_stream 优先发 underlying_symbol；旧数据/异常时用本地主力映射，
        查不到则保留 9999 占位（仍比 KQ/RBL8 这类连续序列安全）。
        """
        if is_contract_of(bar.symbol, bar.contract):
            if _is_month_contract(bar.symbol, bar.contract):
                # B-4 收口 B：真实月份合约是唯一真相，单向回写品种状态；
                # 连续码（9999/KQ/RBL8）永不作真相源。
                instrument = self.instruments.get(bar.symbol)
                if instrument is None or _contract_key(
                    instrument.contract
                ) != _contract_key(bar.contract):
                    # 单向：bar 月份合约 → registry 形式回写一次；之后键相等
                    # 不再写，故不会在 TA505/ta505 之间来回抖动。
                    self._sync_instrument(bar.symbol, bar.contract)
                canonical = _contract_key(bar.contract)
                if canonical != bar.contract:
                    # bar 本身也归一为内部身份键，供 pipeline/持仓/订单复用。
                    return replace(bar, contract=canonical)
            return bar
        instrument = self.instruments.get(bar.symbol)
        if instrument is not None:
            contract = instrument.contract
        else:
            # 延迟导入：main_contract_service 依赖 pandas；沙箱 worker 的
            # 常规路径只需要静态品种元数据，避免为极少数兜底场景常驻
            # OpenBLAS/pandas 内存。
            from ...market_data import resolve as resolve_main_contract

            contract = resolve_main_contract(bar.symbol)
        if not contract:
            # B-4（设计 §4.3）：无可用合约时行为不变，但必须显式告警，禁止静默。
            self.log(
                f"主连 bar 无法归一合约，保留原标签 {bar.symbol} {bar.contract}",
                "WARNING",
                bar.ts,
            )
            return bar
        canonical = _contract_key(contract)
        if canonical == bar.contract:
            return bar
        return replace(bar, contract=canonical)

    def _symbol_of(self, contract: str) -> str:
        known = self._contract_symbols.get(_contract_key(contract))
        if known:
            return known
        return "".join(ch for ch in contract if not ch.isdigit())

    def _remember_trade_id(self, trade_id: str) -> None:
        if trade_id in self._seen_trade_ids:
            return
        if self._trade_id_queue.maxlen and len(self._trade_id_queue) >= self._trade_id_queue.maxlen:
            oldest = self._trade_id_queue[0]
            self._seen_trade_ids.discard(oldest)
        self._trade_id_queue.append(trade_id)
        self._seen_trade_ids.add(trade_id)

    def _apply_fills(self, filled: list[Any]) -> None:
        for order in filled:
            trade_id = str(getattr(order, "trade_id", "") or "").strip()
            if trade_id and trade_id in self._seen_trade_ids:
                self.log(f"重复成交回报已忽略 trade_id={trade_id}", "WARNING")
                continue
            if getattr(order, "avg_fill_price", None) is None:
                continue
            contract = _contract_key(getattr(order, "contract", ""))
            symbol = str(getattr(order, "symbol", "")) or self._symbol_of(contract)
            instrument = self.instruments.get(symbol)
            if instrument is None:
                self.log(f"成交无法匹配品种 {contract}", "WARNING")
                continue
            fill = Fill(
                quantity=Quantity(Decimal(str(order.filled_quantity))),
                price=Price(Decimal(str(order.avg_fill_price))),
            )
            self._contract_symbols[contract] = symbol
            if order.offset is Offset.OPEN:
                position = self.instance.position_for(contract, order.direction, instrument.multiplier)
                position.add(fill)
            else:
                existing = self.instance.positions.get(contract)
                if existing is None or existing.is_flat():
                    self.log(f"平仓找不到持仓 {contract}", "WARNING")
                    continue
                # 平今成交必须扣今仓桶，否则本地今昨仓与柜台相反。
                # 本地今仓不足（恢复/日切偏差）时退化为只扣总量，避免异常
                # 杀死成交回报消费；今昨桶差异留给对账暴露。
                close_today = order.offset is Offset.CLOSE_TODAY
                if close_today and Decimal(existing.today_quantity) < Decimal(fill.quantity):
                    self.log(
                        f"平今成交超过本地今仓 {contract} "
                        f"fill={fill.quantity} today={existing.today_quantity}，"
                        "按总量扣减（今昨桶待对账修复）",
                        "WARNING",
                    )
                    close_today = False
                realized = existing.reduce(fill, close_today=close_today)
                self.instance.daily_pnl = Money(Decimal(self.instance.daily_pnl) + Decimal(realized))
                if existing.is_flat():
                    self.instance.close_position(contract)
            self.portfolio.equity = Money(
                Decimal(self.instance.capital_slice) + Decimal(self.instance.daily_pnl)
            )
            if trade_id:
                self._remember_trade_id(trade_id)
            self._protect_from_fill(order)

    def _protect_from_fill(self, order: Any) -> None:
        if self.external_fills:
            return
        if order.offset is not Offset.OPEN:
            parent = getattr(order, "order_id", "")
            self._protections = [
                p for p in self._protections if p.parent_id != parent
            ]
            return
        stop = getattr(order, "stop_loss_price", None)
        take = getattr(order, "take_profit_price", None)
        if stop is None and take is None:
            return
        parent = str(getattr(order, "order_id", ""))
        direction = order.direction
        contract = str(order.contract)
        symbol = str(order.symbol)
        qty = Decimal(str(order.filled_quantity))
        for kind, price in (("STOP_LOSS", stop), ("TAKE_PROFIT", take)):
            if price is None:
                continue
            self._protections.append(
                _LocalProtection(
                    parent_id=parent,
                    instance_id=self.instance_id,
                    contract=contract,
                    symbol=symbol,
                    direction=direction,
                    quantity=qty,
                    kind=kind,
                    trigger=Decimal(str(price)),
                    trailing_mode=str(getattr(order, "trailing_mode", "NONE")),
                    trail_distance=getattr(order, "trail_distance", None),
                )
            )

    def _process_protections(self, bar: Bar) -> None:
        if self.broker is None or self.external_fills:
            return
        for protection in list(self._protections):
            if protection not in self._protections:
                continue
            if protection.contract != bar.contract and protection.symbol != bar.symbol:
                continue
            is_long = protection.direction is Direction.LONG
            trigger = protection.trigger
            price: Decimal | None = None
            if protection.kind == "STOP_LOSS" and trigger is not None:
                if is_long and Decimal(bar.low) <= trigger:
                    price = min(Decimal(bar.open), trigger)
                elif not is_long and Decimal(bar.high) >= trigger:
                    price = max(Decimal(bar.open), trigger)
            elif protection.kind == "TAKE_PROFIT" and trigger is not None:
                if is_long and Decimal(bar.high) >= trigger:
                    price = max(Decimal(bar.open), trigger)
                elif not is_long and Decimal(bar.low) <= trigger:
                    price = min(Decimal(bar.open), trigger)
            if price is not None:
                self._close_from_protection(protection, price, bar)
                continue
            if protection.trailing_mode not in {"NONE", "TICKS", "PERCENT"} or protection.trail_distance is None:
                continue
            if is_long:
                reference = max(protection.trail_reference or Decimal(bar.high), Decimal(bar.high))
                distance = (
                    protection.trail_distance * self.instruments[bar.symbol].tick_size
                    if protection.trailing_mode == "TICKS"
                    else reference * protection.trail_distance / Decimal("100")
                )
                protection.trigger = max(protection.trigger or reference, reference - distance)
                protection.trail_reference = reference
            else:
                reference = min(protection.trail_reference or Decimal(bar.low), Decimal(bar.low))
                distance = (
                    protection.trail_distance * self.instruments[bar.symbol].tick_size
                    if protection.trailing_mode == "TICKS"
                    else reference * protection.trail_distance / Decimal("100")
                )
                protection.trigger = min(protection.trigger or reference, reference + distance)
                protection.trail_reference = reference

    def _close_from_protection(
        self, protection: _LocalProtection, price: Decimal, bar: Bar
    ) -> None:
        assert self.broker is not None
        order = Order(
            order_id=f"PROT-{protection.parent_id}-{protection.kind}",
            idempotency_key=f"protect:{protection.parent_id}:{protection.kind}",
            instance_id=self.instance_id,
            contract=protection.contract,
            symbol=protection.symbol,
            direction=protection.direction.opposite,
            offset=Offset.CLOSE,
            quantity=Quantity(protection.quantity),
            price_type=PriceType.MARKET,
        )
        self.broker.force_fill(order, Quantity(protection.quantity), Price(price), bar.ts)
        self._apply_fills([order])
        self._protections = [
            p for p in self._protections if p.parent_id != protection.parent_id
        ]
        self.log(
            f"回测保护单触发 {protection.kind} {protection.contract} "
            f"qty={protection.quantity} price={price}",
            "WARNING",
            bar.ts,
        )


class _BacktestCodeRuntimeView:
    """``StrategyRuntime`` 的 SDK 只读视图适配器（CODE 回测专用）。

    runtime 本身有可写的 ``bars``/``state`` 同名属性；本适配器把它们隔离在
    后面，``CodeContext`` 只能通过 ``bars()``/``state()`` 读取、通过
    ``save_state``/``set_phase``/``set_reason`` 写受限字段，拿不到 runtime。
    """

    __slots__ = ("_runtime",)

    def __init__(self, runtime: StrategyRuntime) -> None:
        self._runtime = runtime

    @property
    def instance_id(self) -> str:
        return self._runtime.instance_id

    def _minutes(self, symbol: str, timeframe: str) -> int:
        minutes = _minutes(timeframe)
        if (symbol, minutes) not in self._runtime.subscriptions:
            raise StrategyRuntimeError(
                f"品种 {symbol!r} 的周期 {timeframe!r} 不在策略订阅内"
            )
        return minutes

    def bars(self, symbol: str, timeframe: str, n: int) -> list[Bar]:
        minutes = self._minutes(symbol, timeframe)
        rows = self._runtime.bars.get((symbol, minutes), [])
        return list(rows[-n:]) if n > 0 else []

    def indicator(
        self,
        name: str,
        symbol: str,
        timeframe: str,
        params: Mapping[str, object],
    ) -> IndicatorValue | None:
        minutes = self._minutes(symbol, timeframe)
        rows = self._runtime.bars.get((symbol, minutes), [])
        if not rows:
            return None
        params_key = tuple(sorted((str(k), str(v)) for k, v in params.items()))
        key = (symbol, timeframe, name, params_key)
        close_ts = rows[-1].ts + timedelta(minutes=minutes)
        cached = self._runtime._indicator_cache.get(key)  # noqa: SLF001 - 回测适配器读指标缓存
        if cached is not None and cached.bar_close_ts == close_ts:
            return cached
        state = self._runtime._indicator_states.setdefault(key, {})  # noqa: SLF001 - 回测适配器读写指标状态
        value = compute_indicator(name, params, rows, state)
        if value is None:
            # 数据不足：不写缓存（下一根继续尝试），由 SDK 转 UNKNOWN。
            return None
        previous = self._runtime._indicator_prev.get(key)  # noqa: SLF001 - 回测适配器读指标缓存
        result = IndicatorValue(value=value, prev=previous, bar_close_ts=close_ts)
        self._runtime._indicator_prev[key] = value  # noqa: SLF001 - 回测适配器写指标 prev 缓存
        self._runtime._indicator_cache[key] = result  # noqa: SLF001 - 回测适配器写指标结果缓存
        return result

    def position(self, symbol: str) -> PositionView | None:
        return self._runtime.position(symbol)

    def positions(self) -> list[PositionView]:
        return self._runtime.positions()

    def orders(self) -> list[OrderView]:
        # 回测在信号 bar 直接提交 broker，下一根执行 bar 撮合；没有实盘
        # ``strategy_order_intents`` 那样的活动 intent 队列。
        return []

    def state(self, symbol: str | None) -> Mapping[str, Any]:
        # 回测内核只有一份实例 state（无 per-rule 状态），symbol 仅由 SDK
        # 用于跨品种访问约束；回测不区分品种。
        del symbol
        return dict(self._runtime.state)

    def set_phase(self, value: str, symbol: str) -> None:
        del symbol
        self._runtime.state["phase"] = value

    def set_reason(self, value: str, symbol: str) -> None:
        del symbol
        self._runtime.state["reason"] = value

    def log(self, message: str, level: str = "INFO") -> None:
        self._runtime.log(message, level)

    def save_state(self, state: Mapping[str, Any]) -> None:
        self._runtime.save_state(state)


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
