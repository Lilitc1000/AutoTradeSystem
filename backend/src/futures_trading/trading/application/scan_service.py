"""参数扫描服务（批次 3 A3）：多信号周期 × 参数网格 × 单执行周期。

契约（设计页 §D2/§D3、INV-B3-01～08/11/13～15）：

- 请求只接受 ``signal_intervals``（1..4，去重后按分钟升序）与单值
  ``execution_interval``（真实参与撮合）；旧单值 ``interval`` 已删除。
- 候选 = ``(signal_interval, 参数组合)`` 笛卡尔积；``execution_interval``
  是全局单值，不作为候选维度。
- 候选**线性**执行：同一时刻只跑一个候选，每个候选独立
  ``BuiltinSignalRuntime``/``BacktestBroker``/``Portfolio``，不共享持仓、
  不写 DB/ownership。单候选失败进 ``failures``，0 成功才 422。
- **候选信号序列隔离**（INV-B3-01/04）：``_execute_candidate`` 只把
  ``candidate.signal_interval`` 对应分钟数的 ``signal_bars`` 传给引擎，
  禁止把多周期候选的全量序列一并喂入（否则 15m/day 候选会混合历史）。
- 信号周期非法 422 ``SCAN_SIGNAL_INTERVAL_INVALID``；执行周期缺失/非法
  422 ``SCAN_EXECUTION_INTERVAL_INVALID``；**慢执行（``signal < execution``）
  合法**，不再在预检阶段拦截。
- 慢执行数据前序覆盖：每个品种/信号周期必须存在可撮合的 execution bar，
  否则 422 ``SCAN_DATA_MISSING(cycle=confirmation)``，由 A2c pending 分支
  在 execution bar open 用截断视图重确认。
- 结果排序键固定：``(-sharpe, -total_return_pct, max_drawdown_pct,
  interval_minutes(signal_interval), params_tuple)``，同输入可复现。
- ``roll_adjust`` 与回测任务同口径（``difference``/``ratio``/``none``，默认
  ``ratio``）：非法值预检 422 ``SCAN_ROLL_ADJUST_INVALID``，值原样传入
  ``BacktestConfig``/引擎，报告与结果契约不变。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from itertools import product
from typing import Any

from ...common.errors import ValidationError
from ...common.instrument_registry import get_instrument
from ...common.market_data_dto import Bar
from ..domain.model.strategy import StrategyType
from ..domain.service.cost_model import CostModel
from ..infrastructure.backtest.engine import BacktestConfig
from ..infrastructure.market_data.parquet_store import DATA_ROOT, load_bars
from .backtest_service import MIN_BARS_IN_RANGE, _filter_bars_by_day, _interval_minutes
from .builtin_signal_runtime import BuiltinSignalRuntime
from .metrics import compute_instance_metrics
from .pending_execution import PENDING_STAT_KEYS, empty_pending_stats
from .roll import (
    DEFAULT_ROLL_ADJUST,
    ROLL_ADJUST_MODES,
    RollBook,
    normalize_contracts,
)
from .strategy_backtest import MultiPeriodBacktestEngine

GRID_PARAM_ORDER = ("fast_window", "slow_window", "atr_window")
DEFAULT_PARAMS = {"fast_window": 10, "slow_window": 30, "atr_window": 20}
# 与设计 §D2 / §13 #1 一致：执行周期允许集合与信号周期相同。
SUPPORTED_INTERVALS = ("1m", "3m", "5m", "15m", "30m", "60m", "4h", "day")
MAX_SIGNAL_INTERVALS = 4
MAX_GRID_PARAMS = 2
MAX_GRID_VALUES = 20
MAX_CANDIDATES = 100
# B-5：扫描与回测任务同口径的指标序列复权模式；值集合见 roll.ROLL_ADJUST_MODES。

CandidateHook = Callable[["ScanCandidate"], None]


class ScanRequestError(Exception):
    """扫描请求预检失败；router 统一映射为 422 ``{code,message,context}``。"""

    status_code = 422

    def __init__(self, code: str, message: str, **context: object) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.context = dict(context)


@dataclass(frozen=True)
class ScanCandidate:
    """一个待执行候选（规范化顺序 + 固定参数键顺序）。"""

    candidate_index: int
    signal_interval: str
    params: dict[str, int]


@dataclass(frozen=True)
class ScanPlan:
    """规范化后的扫描计划（预检通过，执行前不再改变顺序）。"""

    symbols: tuple[str, ...]
    signal_intervals: tuple[str, ...]
    execution_interval: str
    roll_adjust: str
    grid: dict[str, tuple[int, ...]]
    candidates: tuple[ScanCandidate, ...]
    initial_capital: Decimal
    risk_per_trade_pct: Decimal
    stop_multiplier: Decimal
    start_date: date | None
    end_date: date | None


@dataclass(frozen=True)
class ScanData:
    """扫描预加载数据：所有信号周期 + 执行周期；候选只读复用。"""

    signal_bars: dict[tuple[str, int], list[Bar]]
    execution_bars: dict[str, list[Bar]]
    instruments: dict[str, Any]
    roll_book: RollBook


@dataclass(frozen=True)
class ScanExecution:
    """候选执行结果：成功行与失败项（失败不丢弃）。"""

    results: list[dict[str, Any]]
    failures: list[dict[str, Any]]


# ---- 预检 / 规范化 ----


def normalize_scan(raw: Mapping[str, Any]) -> ScanPlan:
    """校验并规范化扫描请求；任何非法输入在加载/执行前 422（fail-closed）。"""
    symbols = tuple(
        dict.fromkeys(str(symbol) for symbol in (raw.get("symbols") or []) if str(symbol))
    )
    if not symbols:
        raise ScanRequestError("SCAN_DATA_MISSING", "请至少选择一个品种")

    requested = [str(interval) for interval in (raw.get("signal_intervals") or [])]
    # 去重（保序去重）后按分钟升序规范化：候选评估顺序完全确定（INV-B3-01）。
    signals = list(dict.fromkeys(interval for interval in requested if interval))
    if not signals:
        raise ScanRequestError("SCAN_SIGNAL_INTERVALS_EMPTY", "请至少选择一个信号周期")
    if len(signals) > MAX_SIGNAL_INTERVALS:
        raise ScanRequestError(
            "SCAN_SIGNAL_INTERVALS_TOO_MANY",
            f"信号周期最多 {MAX_SIGNAL_INTERVALS} 个（当前 {len(signals)}）",
            signal_intervals=signals,
        )
    for interval in signals:
        _require_interval(interval, "信号周期")
    signals.sort(key=_interval_minutes)

    execution = str(raw.get("execution_interval") or "").strip()
    if not execution:
        raise ScanRequestError(
            "SCAN_EXECUTION_INTERVAL_INVALID", "必须指定执行周期"
        )
    _require_interval(execution, "执行周期")

    base_params = _normalize_base_params(raw.get("params"))
    grid = _normalize_grid(raw.get("grid"))
    combos = _param_combinations(grid)
    candidate_count = len(signals) * len(combos)
    if candidate_count > MAX_CANDIDATES:
        raise ScanRequestError(
            "SCAN_TOO_MANY_CANDIDATES",
            f"候选数 {candidate_count} 超过上限 {MAX_CANDIDATES}",
            candidate_count=candidate_count,
        )

    candidates: list[ScanCandidate] = []
    index = 0
    for interval in signals:
        for combo in combos:
            params = {**base_params, **combo}
            _validate_candidate_params(params, interval)
            candidates.append(
                ScanCandidate(
                    candidate_index=index,
                    signal_interval=interval,
                    params=params,
                )
            )
            index += 1

    start_date = _optional_date(raw.get("start_date"), "start_date")
    end_date = _optional_date(raw.get("end_date"), "end_date")
    if start_date and end_date and start_date > end_date:
        raise ScanRequestError("SCAN_GRID_INVALID", "起始日期不能晚于结束日期")

    roll_adjust = str(raw.get("roll_adjust") or DEFAULT_ROLL_ADJUST)
    if roll_adjust not in ROLL_ADJUST_MODES:
        raise ScanRequestError(
            "SCAN_ROLL_ADJUST_INVALID",
            f"roll_adjust 必须是 {'/'.join(ROLL_ADJUST_MODES)}，收到 {roll_adjust}",
            roll_adjust=roll_adjust,
        )

    return ScanPlan(
        symbols=symbols,
        signal_intervals=tuple(signals),
        execution_interval=execution,
        roll_adjust=roll_adjust,
        grid=grid,
        candidates=tuple(candidates),
        initial_capital=_positive_decimal(raw.get("initial_capital"), "initial_capital", Decimal("1000000")),
        risk_per_trade_pct=_risk_pct(raw.get("risk_per_trade_pct")),
        stop_multiplier=_positive_decimal(raw.get("stop_multiplier"), "stop_multiplier", Decimal("2")),
        start_date=start_date,
        end_date=end_date,
    )


def _require_interval(interval: str, label: str) -> None:
    if interval not in SUPPORTED_INTERVALS:
        raise ScanRequestError(
            "SCAN_EXECUTION_INTERVAL_INVALID"
            if label == "执行周期"
            else "SCAN_SIGNAL_INTERVAL_INVALID",
            f"不支持的{label}：{interval}",
            interval=interval,
        )


def _normalize_base_params(raw: Any) -> dict[str, int]:
    values = dict(raw) if isinstance(raw, Mapping) else {}
    unknown = set(values) - set(GRID_PARAM_ORDER)
    if unknown:
        raise ScanRequestError(
            "SCAN_GRID_INVALID",
            f"扫描参数只支持 {', '.join(GRID_PARAM_ORDER)}，收到 {sorted(unknown)}",
            params=sorted(unknown),
        )
    base = dict(DEFAULT_PARAMS)
    for key in GRID_PARAM_ORDER:
        if key in values:
            base[key] = _param_int(values[key], key)
    return base


def _normalize_grid(raw: Any) -> dict[str, tuple[int, ...]]:
    values = dict(raw) if isinstance(raw, Mapping) else {}
    if not values:
        raise ScanRequestError("SCAN_GRID_INVALID", "扫描网格不能为空")
    if len(values) > MAX_GRID_PARAMS:
        raise ScanRequestError(
            "SCAN_GRID_INVALID",
            f"参数个数 {len(values)} 超过上限 {MAX_GRID_PARAMS}（防止组合空间爆炸）",
        )
    unknown = set(values) - set(GRID_PARAM_ORDER)
    if unknown:
        raise ScanRequestError(
            "SCAN_GRID_INVALID",
            f"扫描参数只支持 {', '.join(GRID_PARAM_ORDER)}，收到 {sorted(unknown)}",
        )
    grid: dict[str, tuple[int, ...]] = {}
    for key in GRID_PARAM_ORDER:
        if key not in values:
            continue
        raw_values = values[key]
        if not isinstance(raw_values, (list, tuple)) or not raw_values:
            raise ScanRequestError("SCAN_GRID_INVALID", f"参数 {key} 的扫描值不能为空")
        parsed = sorted({_param_int(value, key) for value in raw_values})
        if len(parsed) > MAX_GRID_VALUES:
            raise ScanRequestError(
                "SCAN_TOO_MANY_CANDIDATES",
                f"参数 {key} 的扫描值 {len(parsed)} 个超过上限 {MAX_GRID_VALUES}",
                param=key,
            )
        grid[key] = tuple(parsed)
    return grid


def _param_combinations(grid: Mapping[str, tuple[int, ...]]) -> list[dict[str, int]]:
    keys = [key for key in GRID_PARAM_ORDER if key in grid]
    return [dict(zip(keys, combo, strict=True)) for combo in product(*(grid[key] for key in keys))]


def _validate_candidate_params(params: Mapping[str, int], interval: str) -> None:
    if params["fast_window"] >= params["slow_window"]:
        raise ScanRequestError(
            "SCAN_GRID_INVALID",
            f"快线窗口必须小于慢线窗口（{params['fast_window']} >= {params['slow_window']}）",
            signal_interval=interval,
        )
    if params["atr_window"] < 2:
        raise ScanRequestError(
            "SCAN_GRID_INVALID",
            f"ATR 窗口至少为 2（当前 {params['atr_window']}）",
            signal_interval=interval,
        )


def _param_int(value: object, key: str) -> int:
    if isinstance(value, bool):
        raise ScanRequestError("SCAN_GRID_INVALID", f"参数 {key} 必须是正整数")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ScanRequestError(
            "SCAN_GRID_INVALID", f"参数 {key} 的值不是整数：{value}"
        ) from exc
    if number != number.to_integral_value() or number <= 0:
        raise ScanRequestError("SCAN_GRID_INVALID", f"参数 {key} 必须是正整数：{value}")
    return int(number)


def _positive_decimal(raw: object, field: str, default: Decimal) -> Decimal:
    try:
        value = Decimal(str(raw if raw not in (None, "") else default))
    except (InvalidOperation, ValueError) as exc:
        raise ScanRequestError("SCAN_GRID_INVALID", f"{field} 格式非法") from exc
    if value <= 0:
        raise ScanRequestError("SCAN_GRID_INVALID", f"{field} 必须为正")
    return value


def _risk_pct(raw: object) -> Decimal:
    value = _positive_decimal(raw, "risk_per_trade_pct", Decimal("0.01"))
    if value > 1:
        raise ScanRequestError("SCAN_GRID_INVALID", "risk_per_trade_pct 必须在 (0, 1] 区间")
    return value


def _optional_date(raw: object, field: str) -> date | None:
    if raw in (None, ""):
        return None
    if isinstance(raw, date):
        return raw
    try:
        return date.fromisoformat(str(raw))
    except ValueError as exc:
        raise ScanRequestError("SCAN_GRID_INVALID", f"{field} 日期格式非法，应为 YYYY-MM-DD") from exc


# ---- 数据预检 ----


def load_scan_data(plan: ScanPlan) -> ScanData:
    """预加载所有品种信号/执行周期行情；任一缺失 422，不执行候选。"""
    instruments: dict[str, Any] = {}
    for symbol in plan.symbols:
        try:
            instruments[symbol] = get_instrument(symbol)
        except KeyError as exc:
            raise ScanRequestError(
                "SCAN_DATA_MISSING", f"未注册品种：{symbol}", symbol=symbol
            ) from exc

    cache: dict[tuple[str, str], list[Bar]] = {}

    def load(symbol: str, interval: str, cycle: str) -> list[Bar]:
        key = (symbol, interval)
        cached = cache.get(key)
        if cached is not None:
            return cached
        bars = _load_interval_bars(plan, symbol, interval, cycle)
        cache[key] = bars
        return bars

    signal_bars: dict[tuple[str, int], list[Bar]] = {}
    execution_bars: dict[str, list[Bar]] = {}
    for symbol in plan.symbols:
        for interval in plan.signal_intervals:
            signal_bars[(symbol, _interval_minutes(interval))] = load(
                symbol, interval, "signal"
            )
        execution_bars[symbol] = load(symbol, plan.execution_interval, "execution")

    _validate_slow_execution_coverage(plan, signal_bars, execution_bars)
    return ScanData(
        signal_bars=signal_bars,
        execution_bars=execution_bars,
        instruments=instruments,
        roll_book=_load_scan_roll_book(plan.start_date, plan.end_date),
    )


def _load_interval_bars(
    plan: ScanPlan, symbol: str, interval: str, cycle: str
) -> list[Bar]:
    label = "执行数据" if cycle == "execution" else "历史数据"
    loaded = load_bars(symbol, interval)
    if not loaded:
        raise ScanRequestError(
            "SCAN_DATA_MISSING",
            f"品种 {symbol} 无 {interval} {label}",
            symbol=symbol,
            interval=interval,
            cycle=cycle,
        )
    if plan.start_date is None and plan.end_date is None:
        chosen = loaded
    else:
        span = _range_label(plan.start_date, plan.end_date)
        filtered = _filter_bars_by_day(loaded, plan.start_date, plan.end_date)
        if not filtered:
            raise ScanRequestError(
                "SCAN_DATA_MISSING",
                f"品种 {symbol} 在 {span} 内无 {interval} {label}",
                symbol=symbol,
                interval=interval,
                cycle=cycle,
            )
        if len(filtered) < MIN_BARS_IN_RANGE:
            raise ScanRequestError(
                "SCAN_DATA_MISSING",
                f"品种 {symbol} 在 {span} 内 {interval} {label}不足"
                f"（{len(filtered)} 根，至少需要 {MIN_BARS_IN_RANGE} 根）",
                symbol=symbol,
                interval=interval,
                cycle=cycle,
            )
        chosen = filtered
    # 与单周期回测同源：回测内单品种单标签，禁止中途切真实合约。
    return normalize_contracts({symbol: list(chosen)})[symbol]


def _validate_slow_execution_coverage(
    plan: ScanPlan,
    signal_bars: Mapping[tuple[str, int], list[Bar]],
    execution_bars: Mapping[str, list[Bar]],
) -> None:
    """慢执行前序覆盖（设计 §5.1 #7）：执行序列必须能承接首根信号。

    只要存在一根 ``exec_bar.ts >= 首根 signal bar 收盘`` 的执行 bar，pending
    就有下一根 open 可重确认；若执行序列整体早于信号序列（或缺失），运行期
    只会空转过期，必须提前 422 ``cycle=confirmation``，不得冒充成功。
    """
    execution_minutes = _interval_minutes(plan.execution_interval)
    for symbol in plan.symbols:
        exec_bars = execution_bars.get(symbol, [])
        for interval in plan.signal_intervals:
            minutes = _interval_minutes(interval)
            if minutes >= execution_minutes:
                continue
            bars = signal_bars.get((symbol, minutes), [])
            if not bars:
                continue
            first_signal_close = bars[0].ts + timedelta(minutes=minutes)
            if not any(bar.ts >= first_signal_close for bar in exec_bars):
                raise ScanRequestError(
                    "SCAN_DATA_MISSING",
                    f"品种 {symbol} 慢执行缺少可撮合的执行 bar"
                    f"（{interval} 首根信号收盘 {first_signal_close.isoformat()} "
                    f"晚于执行序列末根）",
                    symbol=symbol,
                    interval=interval,
                    cycle="confirmation",
                )


def _range_label(start: date | None, end: date | None) -> str:
    if start and end:
        return f"{start.isoformat()} 至 {end.isoformat()}"
    if start:
        return f"{start.isoformat()} 起"
    return f"{end.isoformat()} 前" if end else "全部历史"


def _load_scan_roll_book(start: date | None, end: date | None) -> RollBook:
    return RollBook.load_default(DATA_ROOT).within(start, end)


# ---- 线性执行 ----


def scan_candidates(
    plan: ScanPlan,
    data: ScanData,
    cost_model: CostModel,
    *,
    on_start: CandidateHook | None = None,
    on_end: CandidateHook | None = None,
) -> ScanExecution:
    """按规范化顺序线性执行候选；同一时刻至多一个候选活跃。"""
    results: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for candidate in plan.candidates:
        if on_start is not None:
            on_start(candidate)
        try:
            results.append(_execute_candidate(plan, data, cost_model, candidate))
        except Exception as exc:  # noqa: BLE001 - 单候选隔离：失败进 failures，不丢全部
            failures.append(_failure_row(plan, candidate, exc))
        finally:
            if on_end is not None:
                on_end(candidate)

    ordered, invalid = _sorted_results(plan, results)
    failures.extend(invalid)
    if not ordered:
        raise ScanRequestError(
            "SCAN_ALL_CANDIDATES_FAILED",
            f"{len(plan.candidates)} 个候选全部失败",
            candidate_count=len(plan.candidates),
            failures=failures,
        )
    return ScanExecution(results=ordered, failures=failures)


def _execute_candidate(
    plan: ScanPlan,
    data: ScanData,
    cost_model: CostModel,
    candidate: ScanCandidate,
) -> dict[str, Any]:
    """执行单个候选：独立 runtime/broker/portfolio，不共享持仓。

    引擎只接收本候选 ``signal_interval`` 的信号序列（按分钟数过滤），
    不传全部信号周期；否则 15m/day 候选会读到彼此的历史并互相污染。
    """
    signal_minutes = _interval_minutes(candidate.signal_interval)
    universe = set(plan.symbols)
    signal_bars = {
        (symbol, minutes): bars
        for (symbol, minutes), bars in data.signal_bars.items()
        if minutes == signal_minutes and symbol in universe
    }
    missing = [
        symbol
        for symbol in plan.symbols
        if (symbol, signal_minutes) not in signal_bars
    ]
    if missing:
        # 预检应已 fail-closed；手工构造 ScanData 缺序列时也不得静默空跑。
        raise ValidationError(
            f"候选 {candidate.signal_interval} 缺少信号序列：{', '.join(missing)}"
        )
    config = BacktestConfig(
        strategy_type=StrategyType.TREND_ATR,
        param_version=1,
        universe=plan.symbols,
        params=dict(candidate.params),
        initial_capital=plan.initial_capital,
        risk_per_trade_pct=plan.risk_per_trade_pct,
        stop_multiplier=plan.stop_multiplier,
        cost_model=cost_model,
        roll_book=data.roll_book,
        interval=candidate.signal_interval,
        roll_adjust=plan.roll_adjust,
    )
    runtime = BuiltinSignalRuntime(config, data.instruments)
    engine = MultiPeriodBacktestEngine(
        runtime,
        signal_bars,
        data.execution_bars,
        roll_book=data.roll_book,
        roll_adjust=config.roll_adjust,
    )
    result = engine.run()
    metrics = compute_instance_metrics(
        result.equity_curve,
        result.trades,
        plan.initial_capital,
        risk_budget_per_trade=plan.initial_capital * plan.risk_per_trade_pct,
    )
    pending_stats = result.pending_stats or empty_pending_stats()
    return {
        "candidate_index": candidate.candidate_index,
        "signal_interval": candidate.signal_interval,
        "execution_interval": plan.execution_interval,
        "params": {key: str(candidate.params[key]) for key in GRID_PARAM_ORDER},
        "total_return_pct": str(round(metrics.total_return_pct, 4)),
        "max_drawdown_pct": str(round(metrics.max_drawdown_pct, 4)),
        "sharpe": str(round(metrics.sharpe, 4)),
        "round_trips": int(metrics.round_trips),
        "pending_stats": pending_stats,
    }


def _failure_row(
    plan: ScanPlan, candidate: ScanCandidate, exc: Exception
) -> dict[str, Any]:
    return {
        "candidate_index": candidate.candidate_index,
        "signal_interval": candidate.signal_interval,
        "execution_interval": plan.execution_interval,
        "params": {key: str(candidate.params[key]) for key in GRID_PARAM_ORDER},
        "code": "CANDIDATE_FAILED",
        "message": str(exc) or type(exc).__name__,
    }


def _sorted_results(
    plan: ScanPlan, results: Sequence[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """稳定排序；指标不可解析视为候选失败，不参与成功排序（INV-B3-06）。"""
    by_index = {candidate.candidate_index: candidate for candidate in plan.candidates}
    decorated: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    invalid: list[dict[str, Any]] = []
    for row in results:
        candidate = by_index[int(row["candidate_index"])]
        try:
            key = (
                -Decimal(str(row["sharpe"])),
                -Decimal(str(row["total_return_pct"])),
                Decimal(str(row["max_drawdown_pct"])),
                _interval_minutes(candidate.signal_interval),
                tuple(candidate.params[name] for name in GRID_PARAM_ORDER),
            )
        except (InvalidOperation, ValueError):
            invalid.append(
                {
                    **row,
                    "code": "SCAN_RESULT_INVALID",
                    "message": "候选指标无法解析，按失败处理",
                }
            )
            continue
        decorated.append((key, row))
    decorated.sort(key=lambda item: item[0])
    return [row for _key, row in decorated], invalid


def build_scan_response(plan: ScanPlan, execution: ScanExecution) -> dict[str, Any]:
    """扫描成功响应（旧 ``grid+四指标`` 形状已删除，不保留双路径）。"""
    return {
        "signal_intervals": list(plan.signal_intervals),
        "execution_interval": plan.execution_interval,
        "grid": {
            key: [str(value) for value in plan.grid[key]]
            for key in GRID_PARAM_ORDER
            if key in plan.grid
        },
        "candidate_count": len(plan.candidates),
        "evaluated_count": len(plan.candidates),
        "partial": bool(execution.failures),
        "results": execution.results,
        "failures": execution.failures,
        "pending_stats": _aggregate_pending_stats(execution.results),
    }


def _aggregate_pending_stats(results: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """汇总各候选 pending_stats；快执行/旧 fake 行缺失按零值处理。"""
    total = empty_pending_stats()
    for row in results:
        row_stats = row.get("pending_stats")
        if not isinstance(row_stats, Mapping):
            continue
        for key in PENDING_STAT_KEYS:
            value = row_stats.get(key, 0)
            try:
                total[key] += int(value)
            except (TypeError, ValueError):
                continue
    return total


def prepare_scan(raw: Mapping[str, Any]) -> tuple[ScanPlan, ScanData]:
    """结构/参数/执行周期/候选上限/数据覆盖预检；成本模型之前 fail-closed。"""
    plan = normalize_scan(raw)
    return plan, load_scan_data(plan)


def execute_scan(
    plan: ScanPlan,
    data: ScanData,
    cost_model: CostModel,
    *,
    on_start: CandidateHook | None = None,
    on_end: CandidateHook | None = None,
) -> dict[str, Any]:
    """线性执行预检后的扫描计划并组装响应。"""
    if cost_model is None:
        raise ValidationError("回测缺少 CostModel：必须由 backtest_service 用 DB 成本配置构建")
    execution = scan_candidates(
        plan, data, cost_model, on_start=on_start, on_end=on_end
    )
    return build_scan_response(plan, execution)


__all__ = [
    "CandidateHook",
    "ScanCandidate",
    "ScanData",
    "ScanExecution",
    "ScanPlan",
    "ScanRequestError",
    "build_scan_response",
    "execute_scan",
    "load_scan_data",
    "normalize_scan",
    "prepare_scan",
    "scan_candidates",
]
