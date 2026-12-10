"""参数扫描服务（CODE 策略）：多信号周期 × 参数网格 × 单执行周期。

- 扫描对象是用户/默认 **CODE** 策略版本（``strategy_id + strategy_version``）；
  请求只接受 ``signal_intervals``（1..4，去重后按分钟升序）与单值
  ``execution_interval``。IR 版本由 ``scan_ir`` 在同结构/同响应契约下执行，
  本模块只负责 CODE；CODE 候选在 bwrap 内执行，IR 候选不走沙箱。
- 候选 = ``(signal_interval, 参数组合)`` 笛卡尔积；``execution_interval``
  是全局单值，不作为候选维度。基准参数来自策略版本 ``params``，请求
  ``params`` 覆盖基准，``grid`` 再做组合。
- ``grid`` 按策略版本 ``params_schema`` 校验：参数名必须在 schema 中，
  只允许整数类型（``int``/``integer``/``long``，或裸默认值为整数），
  扫描值须为整数并满足 schema ``min``/``max``。``scannable_int_fields`` /
  ``normalize_int_grid`` 与 IR 扫描共用，避免两套网格口径漂移。
- 候选**线性**执行：同一时刻只跑一个候选，每个候选独立
  ``StrategyRuntime``/``BacktestBroker``/``Portfolio``，不共享持仓、
  不写 DB/ownership。单候选失败进 ``failures``，0 成功才 422。
- 用户策略代码只在 bwrap 沙箱内执行（``run_sandboxed_scan``），父进程不执行
  用户代码；沙箱内只读行情，无 DB/Redis/CTP 凭证。
- 结果排序键固定：``(-sharpe, -total_return_pct, max_drawdown_pct,
  interval_minutes(signal_interval), params_tuple)``，同输入可复现。
- 响应 ``strategy_id``/``strategy_version`` 取实际策略版本（不再为 null），
  IR/CODE 共用同一字段集合。
"""

from __future__ import annotations

import json
import subprocess
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from itertools import product
from time import monotonic
from typing import Any

from .....common.errors import ValidationError
from .....common.instrument_registry import get_instrument
from .....common.market_data_dto import Bar
from .....common.trading_calendar import ensure_cache_readable
from .....platform.sandbox import SandboxLimits, build_sandbox_command, sandbox_preexec
from ....domain.service.cost_model import CostModel
from ....infrastructure.market_data.contract_chain import load_contract_map
from ....infrastructure.market_data.parquet_store import DATA_ROOT, load_bars
from ...roll import DEFAULT_ROLL_ADJUST, ROLL_ADJUST_MODES, RollBook, normalize_contracts
from ..contract.schema import param_type, param_value_error
from ..live.strategy_runtime import StrategyRuntime
from .backtest_service import MIN_BARS_IN_RANGE, _filter_bars_by_day, _interval_minutes
from .metrics import compute_instance_metrics
from .scan_sandbox import (
    ScanExecutionCancelled,
    ScanExecutionTimeout,
    iter_sandbox_messages,
)
from .strategy_backtest import MultiPeriodBacktestEngine

# 与设计 §D2 / §13 #1 一致：执行周期允许集合与信号周期相同。
SUPPORTED_INTERVALS = ("1m", "3m", "5m", "15m", "30m", "60m", "4h", "day")
MAX_SIGNAL_INTERVALS = 4
MAX_GRID_PARAMS = 2
MAX_GRID_VALUES = 20
MAX_CANDIDATES = 100

CandidateHook = Callable[["ScanCandidate"], None]


class ScanRequestError(Exception):
    """扫描请求预检/执行失败；router 统一映射为 ``{code,message,context}``。

    默认 ``status_code=422``；投递链路的失败（413/429/503/504）由 dispatch
    显式传入状态码，router 不猜测、不静默降级。
    """

    status_code = 422

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int | None = None,
        **context: object,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.context = dict(context)
        if status_code is not None:
            self.status_code = status_code


@dataclass(frozen=True)
class ScanCandidate:
    """一个待执行候选（规范化顺序 + 参数组合）。"""

    candidate_index: int
    signal_interval: str
    params: dict[str, Any]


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
    strategy_code: str
    strategy_name: str
    code_hash: str
    # IR 扫描复用同一 ScanPlan/响应结构：plan/ir 为冻结快照（CODE 为 None）。
    strategy_id: str | None = None
    strategy_version: int | None = None
    plan: dict[str, Any] | None = None
    ir: dict[str, Any] | None = None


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
    """校验并规范化扫描请求；任何非法输入在加载/执行前 422（fail-closed）."""
    symbols = tuple(
        dict.fromkeys(str(symbol) for symbol in (raw.get("symbols") or []) if str(symbol))
    )
    if not symbols:
        raise ScanRequestError("SCAN_DATA_MISSING", "请至少选择一个品种")

    requested = [str(interval) for interval in (raw.get("signal_intervals") or [])]
    # 去重（保序去重）后按分钟升序规范化：候选评估顺序完全确定。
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

    strategy_code = str(raw.get("strategy_code") or "")
    if not strategy_code.strip():
        raise ScanRequestError(
            "SCAN_STRATEGY_MISSING", "扫描缺少策略代码（只支持 CODE 策略版本）"
        )

    base_params = _normalize_base_params(raw)
    grid = normalize_int_grid(raw.get("grid"), raw.get("params_schema"))
    combos = param_combinations(grid)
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
            candidates.append(
                ScanCandidate(
                    candidate_index=index,
                    signal_interval=interval,
                    params={**base_params, **combo},
                )
            )
            index += 1

    start_date = optional_date(raw.get("start_date"), "start_date")
    end_date = optional_date(raw.get("end_date"), "end_date")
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
        initial_capital=positive_decimal(raw.get("initial_capital"), "initial_capital", Decimal("1000000")),
        risk_per_trade_pct=risk_pct(raw.get("risk_per_trade_pct")),
        stop_multiplier=positive_decimal(raw.get("stop_multiplier"), "stop_multiplier", Decimal("2")),
        start_date=start_date,
        end_date=end_date,
        strategy_code=strategy_code,
        strategy_name=str(raw.get("strategy_name") or ""),
        code_hash=str(raw.get("code_hash") or ""),
        strategy_id=str(raw.get("strategy_id") or "") or None,
        strategy_version=optional_int(raw.get("strategy_version")),
    )


def optional_int(raw: object) -> int | None:
    """``strategy_version`` 兜底解析：非法/缺失返回 None，不臆测版本号。"""
    if isinstance(raw, bool) or raw in (None, ""):
        return None
    try:
        return int(str(raw))
    except (TypeError, ValueError):
        return None


def _require_interval(interval: str, label: str) -> None:
    if interval not in SUPPORTED_INTERVALS:
        raise ScanRequestError(
            "SCAN_EXECUTION_INTERVAL_INVALID"
            if label == "执行周期"
            else "SCAN_SIGNAL_INTERVAL_INVALID",
            f"不支持的{label}：{interval}",
            interval=interval,
        )


def _normalize_base_params(raw: Mapping[str, Any]) -> dict[str, Any]:
    """基准参数 = 策略版本 params，被请求 params 覆盖；非数值直接 422。"""
    base: dict[str, Any] = {}
    version_params = raw.get("base_params")
    if isinstance(version_params, Mapping):
        base.update({str(key): value for key, value in version_params.items()})
    request_params = raw.get("params")
    if isinstance(request_params, Mapping):
        base.update({str(key): value for key, value in request_params.items()})
    return base


def normalize_int_grid(
    raw: Any, params_schema: Any
) -> dict[str, tuple[int, ...]]:
    """按策略版本 ``params_schema`` 校验扫描网格；只允许整数参数。

    CODE 与 IR 共用：参数名必须在 schema 中且为 ``int``，扫描值是整数且满足
    ``min``/``max``；>2 参数或单参数 >20 值显式 422，不静默截断。
    """
    values = dict(raw) if isinstance(raw, Mapping) else {}
    schema = dict(params_schema) if isinstance(params_schema, Mapping) else {}
    if not values:
        raise ScanRequestError("SCAN_GRID_INVALID", "扫描网格不能为空")
    if len(values) > MAX_GRID_PARAMS:
        raise ScanRequestError(
            "SCAN_GRID_INVALID",
            f"参数个数 {len(values)} 超过上限 {MAX_GRID_PARAMS}（防止组合空间爆炸）",
        )
    grid: dict[str, tuple[int, ...]] = {}
    for key in sorted(values):
        name = str(key)
        raw_values = values[key]
        if not name:
            raise ScanRequestError("SCAN_GRID_INVALID", "扫描参数名不能为空")
        field = _scannable_int_field(name, schema)
        if not isinstance(raw_values, (list, tuple)) or not raw_values:
            raise ScanRequestError("SCAN_GRID_INVALID", f"参数 {name} 的扫描值不能为空")
        parsed = sorted({_param_int(value, name, field) for value in raw_values})
        if len(parsed) > MAX_GRID_VALUES:
            raise ScanRequestError(
                "SCAN_TOO_MANY_CANDIDATES",
                f"参数 {name} 的扫描值 {len(parsed)} 个超过上限 {MAX_GRID_VALUES}",
                param=name,
            )
        grid[name] = tuple(parsed)
    return grid


def scannable_int_fields(schema: Any) -> dict[str, dict[str, Any]]:
    """返回 schema 中可扫描的整数参数；IR 用它判断“无 int 参数”。

    ``risk`` 等 ``type=object`` 字段经 ``param_type`` 归一为 ``string``，
    自然被排除；float/bool/enum/string 一律不扫描（第一期 int-only）。
    """
    fields: dict[str, dict[str, Any]] = {}
    if not isinstance(schema, Mapping):
        return fields
    for key, raw_field in schema.items():
        field = dict(raw_field) if isinstance(raw_field, Mapping) else {"default": raw_field}
        if param_type(field) == "int":
            fields[str(key)] = field
    return fields


def _scannable_int_field(name: str, schema: Mapping[str, Any]) -> dict[str, Any]:
    """取扫描参数的 schema 字段；不存在或非整数类型即 422。"""
    if name not in schema:
        raise ScanRequestError(
            "SCAN_GRID_INVALID", f"参数 {name} 不在策略定义中，无法扫描", param=name
        )
    raw_field = schema[name]
    field = dict(raw_field) if isinstance(raw_field, Mapping) else {"default": raw_field}
    if param_type(field) != "int":
        raise ScanRequestError(
            "SCAN_GRID_INVALID",
            f"参数 {name} 不是整数类型，不支持扫描（仅支持整数参数）",
            param=name,
        )
    return field


def _param_int(value: object, key: str, field: dict[str, Any]) -> int:
    if isinstance(value, bool):
        raise ScanRequestError("SCAN_GRID_INVALID", f"参数 {key} 必须是整数")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ScanRequestError(
            "SCAN_GRID_INVALID", f"参数 {key} 的值不是整数：{value}"
        ) from exc
    if number != number.to_integral_value():
        raise ScanRequestError("SCAN_GRID_INVALID", f"参数 {key} 必须是整数：{value}")
    parsed = int(number)
    reason = param_value_error(field, parsed)
    if reason is not None:
        raise ScanRequestError(
            "SCAN_GRID_INVALID", f"参数 {key} 的扫描值 {parsed} {reason}", param=key
        )
    return parsed


def param_combinations(grid: Mapping[str, tuple[int, ...]]) -> list[dict[str, int]]:
    keys = sorted(grid)
    return [dict(zip(keys, combo, strict=True)) for combo in product(*(grid[key] for key in keys))]


def positive_decimal(raw: object, field: str, default: Decimal) -> Decimal:
    try:
        value = Decimal(str(raw if raw not in (None, "") else default))
    except (InvalidOperation, ValueError) as exc:
        raise ScanRequestError("SCAN_GRID_INVALID", f"{field} 格式非法") from exc
    if value <= 0:
        raise ScanRequestError("SCAN_GRID_INVALID", f"{field} 必须为正")
    return value


def risk_pct(raw: object) -> Decimal:
    value = positive_decimal(raw, "risk_per_trade_pct", Decimal("0.01"))
    if value > 1:
        raise ScanRequestError("SCAN_GRID_INVALID", "risk_per_trade_pct 必须在 (0, 1] 区间")
    return value


def optional_date(raw: object, field: str) -> date | None:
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
    # 与 CODE 回测同源：单品种单标签，禁止中途切真实合约。
    return normalize_contracts({symbol: list(chosen)})[symbol]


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
            failures.append(failure_row(plan, candidate, exc))
        finally:
            if on_end is not None:
                on_end(candidate)

    ordered, invalid = sorted_results(plan, results)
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
    """执行单个候选：CODE ``StrategyRuntime`` + ``MultiPeriodBacktestEngine``。

    引擎只接收本候选 ``signal_interval`` 的信号序列（按分钟数过滤），
    不传全部信号周期；每个候选独立 runtime/broker/portfolio，不共享持仓。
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
    try:
        contract_map = load_contract_map()
    except ValidationError:
        contract_map = None
    subscriptions = [
        {"symbol": symbol, "interval": candidate.signal_interval}
        for symbol in plan.symbols
    ]
    runtime = StrategyRuntime(
        instance_id=f"scan-{candidate.candidate_index}",
        strategy_code=plan.strategy_code,
        params=dict(candidate.params),
        subscriptions=subscriptions,
        mode="BACKTEST",
        capital_slice=plan.initial_capital,
        slice_peak=plan.initial_capital,
        daily_pnl=Decimal("0"),
        state={},
        recovering=False,
        risk_per_trade_pct=plan.risk_per_trade_pct,
        stop_multiplier=plan.stop_multiplier,
        execution_interval_minutes=_interval_minutes(plan.execution_interval),
        cost_model=cost_model,
    )
    engine = MultiPeriodBacktestEngine(
        runtime,
        signal_bars,
        data.execution_bars,
        roll_book=data.roll_book,
        contract_map=contract_map,
        roll_adjust=plan.roll_adjust,
    )
    result = engine.run()
    metrics = compute_instance_metrics(
        result.equity_curve,
        result.trades,
        plan.initial_capital,
        risk_budget_per_trade=plan.initial_capital * plan.risk_per_trade_pct,
    )
    return candidate_result_row(candidate, plan.execution_interval, metrics)


def candidate_result_row(
    candidate: ScanCandidate, execution_interval: str, metrics: Any
) -> dict[str, Any]:
    """候选成功行（CODE/IR 共用字段集合与字符串化口径）。"""
    return {
        "candidate_index": candidate.candidate_index,
        "signal_interval": candidate.signal_interval,
        "execution_interval": execution_interval,
        "params": params_payload(candidate.params),
        "total_return_pct": str(round(metrics.total_return_pct, 4)),
        "max_drawdown_pct": str(round(metrics.max_drawdown_pct, 4)),
        "sharpe": str(round(metrics.sharpe, 4)),
        "round_trips": int(metrics.round_trips),
    }


def params_payload(params: Mapping[str, Any]) -> dict[str, str]:
    return {str(key): str(value) for key, value in sorted(params.items())}


def failure_row(
    plan: ScanPlan, candidate: ScanCandidate, exc: Exception
) -> dict[str, Any]:
    return {
        "candidate_index": candidate.candidate_index,
        "signal_interval": candidate.signal_interval,
        "execution_interval": plan.execution_interval,
        "params": params_payload(candidate.params),
        "code": "CANDIDATE_FAILED",
        "message": str(exc) or type(exc).__name__,
    }


def sorted_results(
    plan: ScanPlan, results: Sequence[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """稳定排序；指标不可解析视为候选失败，不参与成功排序。"""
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
                tuple(params_payload(candidate.params).items()),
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
    """扫描成功响应（CODE/IR 同结构；策略 id/版本取实际值，不为 null）。"""
    return {
        "strategy_id": plan.strategy_id,
        "strategy_version": plan.strategy_version,
        "signal_intervals": list(plan.signal_intervals),
        "execution_interval": plan.execution_interval,
        "grid": {
            key: [str(value) for value in plan.grid[key]]
            for key in sorted(plan.grid)
        },
        "candidate_count": len(plan.candidates),
        "evaluated_count": len(plan.candidates),
        "partial": bool(execution.failures),
        "results": execution.results,
        "failures": execution.failures,
    }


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


def _raise_sandbox_error(error: object) -> None:
    """父进程重建子进程结构化扫描错误（JSONL ``type=error`` 的 ``error`` 字段）。

    子进程对 ``ScanRequestError`` 回传 ``{status_code,code,message,context}``；
    父进程重建同一异常，consumer 才能映射为 422+context 而非通用 503。
    旧格式/未知结构（字符串）按内部错误 fail-closed，不猜测状态码。
    """
    if isinstance(error, Mapping):
        raw_status = error.get("status_code")
        status_code = (
            raw_status
            if isinstance(raw_status, int)
            and not isinstance(raw_status, bool)
            and raw_status >= 400
            else None
        )
        context = error.get("context")
        raise ScanRequestError(
            str(error.get("code") or "SCAN_SANDBOX_FAILED"),
            str(error.get("message") or "扫描沙箱失败"),
            status_code=status_code,
            **(dict(context) if isinstance(context, Mapping) else {}),
        )
    raise ValidationError(f"扫描沙箱失败：{error}")


def run_sandboxed_scan(
    raw: Mapping[str, Any],
    cost_snapshot: Mapping[str, Any],
    *,
    exec_timeout_seconds: float | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """在 bwrap 内执行 CODE 参数扫描；父进程不执行用户策略代码。

    子进程只读挂载行情/合约数据，无 DB/Redis/CTP 凭证、无网络；扫描结果
    通过 JSONL stdout 回传。沙箱缺失/协议损坏即 fail-closed。

    ``exec_timeout_seconds`` / ``cancel_event`` 只供 backtest_worker 使用：
    读循环每 0.5s 检查一次，超时或收到退出信号即终止沙箱子进程并抛
    ``ScanExecutionTimeout`` / ``ScanExecutionCancelled``（API 进程不传）。
    """
    request = dict(raw)
    request["cost_snapshot"] = dict(cost_snapshot)
    request["scan"] = True
    # data/ 只读挂载进沙箱；旧缓存 0600 会让沙箱 uid 读不到交易日历。
    ensure_cache_readable()
    argv = build_sandbox_command(
        worker_module="futures_trading.processes.backtest_sandbox_worker",
        data_dir=DATA_ROOT,
    )
    deadline = (
        None
        if exec_timeout_seconds is None
        else monotonic() + max(0.1, float(exec_timeout_seconds))
    )
    proc: subprocess.Popen[bytes] | None = None
    result: dict[str, Any] | None = None
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            preexec_fn=sandbox_preexec(SandboxLimits(memory_mb=2048)),
        )
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(
            (json.dumps({"run_id": "scan", "request": request}, ensure_ascii=False, default=str) + "\n").encode()
        )
        proc.stdin.close()
        for message in iter_sandbox_messages(
            proc, deadline=deadline, cancel_event=cancel_event
        ):
            kind = str(message.get("type", ""))
            if kind == "error":
                _raise_sandbox_error(message.get("error"))
            if kind == "scan_result":
                value = message.get("result")
                if isinstance(value, dict):
                    result = value
        code = proc.wait()
        if code != 0 or result is None:
            raise ValidationError(f"扫描沙箱未返回结果（exit={code}）")
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    return result


__all__ = [
    "CandidateHook",
    "ScanCandidate",
    "ScanData",
    "ScanExecution",
    "ScanExecutionCancelled",
    "ScanExecutionTimeout",
    "ScanPlan",
    "ScanRequestError",
    "build_scan_response",
    "candidate_result_row",
    "execute_scan",
    "failure_row",
    "load_scan_data",
    "normalize_int_grid",
    "normalize_scan",
    "optional_date",
    "optional_int",
    "param_combinations",
    "params_payload",
    "positive_decimal",
    "prepare_scan",
    "risk_pct",
    "run_sandboxed_scan",
    "scannable_int_fields",
    "scan_candidates",
    "sorted_results",
]
