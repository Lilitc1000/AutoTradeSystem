"""IR 参数扫描执行：PLAN/IR 冻结快照 + int-only 参数网格。

与 CODE 扫描（``scan.py``）复用同一套请求/响应契约，但执行语义不同：

- **不执行用户代码**：IR 经 ``validate_ir`` 白名单校验后在 ``backtest_worker``
  线程内直接跑 ``IrBacktestEngine``；不建 bwrap、不 spawn 子进程。
- **PLAN 快照不可改写**：``symbols``/``signal_intervals``/``execution_interval``
  以版本 PLAN 为准；请求中非空且不一致一律 422 ``SCAN_PLAN_MISMATCH``。
- **int-only 网格**：schema 只允许 ``type=int``；float/bool/string/enum 不扫描。
- **参数覆盖只动 ``ir.params``**：版本基础参数 + 请求 ``params`` + 网格组合；
  若某网格字段被任一 ``rule.params`` 覆盖（INV-IR-09 规则级优先），候选覆盖
  不会生效，必须 422 ``SCAN_PARAM_SHADOWED``，不静默跑“假扫描”。
- **IR 不适用换月复权**：扫描内部固定 ``roll_adjust=none``，忽略请求值；
  响应字段集合与 CODE 一致，不新增复权字段。
- **无副作用**：不建 ``BacktestRun``、不写 DB/ownership、不占每日配额。
- 单候选失败进 ``failures``；0 成功 422 ``SCAN_ALL_CANDIDATES_FAILED``。
"""

from __future__ import annotations

import copy
import threading
from collections.abc import Callable, Mapping
from decimal import Decimal
from time import monotonic
from typing import Any

from .....common.errors import ValidationError
from .....common.trading_calendar import is_holiday_margin_day
from ....domain.service.cost_model import CostModel, cost_model_from_snapshot
from ....domain.strategy_contract import StrategyContractViolation, timeframe_minutes
from ....domain.strategy_ir.validator import IrValidation, validate_ir
from ....domain.strategy_plan.validator import validate_plan
from ..live.strategy_ir_runtime import IrRuntime
from .backtest_service import IrBacktestInputs, load_ir_backtest_inputs
from .ir_backtest import IrBacktestEngine
from .metrics import compute_instance_metrics
from .scan import (
    MAX_CANDIDATES,
    ScanCandidate,
    ScanExecution,
    ScanPlan,
    ScanRequestError,
    build_scan_response,
    candidate_result_row,
    failure_row,
    normalize_int_grid,
    optional_date,
    optional_int,
    param_combinations,
    positive_decimal,
    risk_pct,
    scannable_int_fields,
    sorted_results,
)
from .scan_sandbox import ScanExecutionCancelled, ScanExecutionTimeout

# 候选执行前/引擎内统一检查：超时/关闭用异常向上冒泡，不被单候选失败吞掉。
CancelCheck = Callable[[], bool]


def normalize_ir_scan(raw: Mapping[str, Any]) -> ScanPlan:
    """校验并规范化 IR 扫描请求；任何非法输入在加载/执行前 422（fail-closed）。"""
    plan, _ir_result = _normalize_ir_scan(raw)
    return plan


def prepare_ir_scan(raw: Mapping[str, Any]) -> tuple[ScanPlan, IrBacktestInputs]:
    """IR 扫描预检 + 行情/合约/换月一次性加载（候选只读复用）。"""
    plan, ir_result = _normalize_ir_scan(raw)
    try:
        inputs = load_ir_backtest_inputs(
            ir_result.required_data,
            start_date=plan.start_date,
            end_date=plan.end_date,
        )
    except ValidationError as exc:
        raise ScanRequestError("SCAN_DATA_MISSING", str(exc)) from exc
    return plan, inputs


def execute_ir_scan(
    plan: ScanPlan,
    inputs: IrBacktestInputs,
    cost_model: CostModel | None,
    *,
    exec_timeout_seconds: float | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """线性执行 IR 候选并组装与 CODE 同结构的响应。"""
    if cost_model is None:
        raise ValidationError("IR 扫描缺少 CostModel：必须由 API 用 DB 成本配置构建")
    check = _cancel_checker(exec_timeout_seconds, cancel_event)
    execution = scan_ir_candidates(plan, inputs, cost_model, check=check)
    return build_scan_response(plan, execution)


def scan_ir_candidates(
    plan: ScanPlan,
    inputs: IrBacktestInputs,
    cost_model: CostModel,
    *,
    check: CancelCheck,
) -> ScanExecution:
    """按规范化顺序线性执行候选；单候选失败不污染其余候选。"""
    results: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for candidate in plan.candidates:
        check()
        try:
            results.append(_execute_candidate(plan, inputs, cost_model, candidate, check))
        except (ScanExecutionCancelled, ScanExecutionTimeout):
            # 超时/关闭是整批信号：中止剩余候选，不伪装成单候选失败。
            raise
        except Exception as exc:  # noqa: BLE001 - 单候选隔离：失败进 failures
            failures.append(failure_row(plan, candidate, exc))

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


def run_ir_scan(
    raw: Mapping[str, Any],
    cost_snapshot: Mapping[str, Any],
    *,
    exec_timeout_seconds: float | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """worker 侧 IR 扫描入口：预检 → 加载 → 成本快照 → 执行。

    与 CODE ``run_sandboxed_scan`` 同签名（供 ``BacktestScanConsumer`` 分流）；
    IR 为纯数据执行，不进入沙箱、不读取 DB/Redis/CTP 凭证。
    """
    plan, inputs = prepare_ir_scan(raw)
    snapshot = dict(cost_snapshot) if isinstance(cost_snapshot, Mapping) else {}
    cost_model = (
        cost_model_from_snapshot(snapshot, holiday_margin_day=is_holiday_margin_day)
        if snapshot
        else None
    )
    return execute_ir_scan(
        plan,
        inputs,
        cost_model,
        exec_timeout_seconds=exec_timeout_seconds,
        cancel_event=cancel_event,
    )


# ---- 预检 / 规范化 ----


def _normalize_ir_scan(raw: Mapping[str, Any]) -> tuple[ScanPlan, IrValidation]:
    plan_payload = raw.get("plan")
    ir_payload = raw.get("ir")
    if not isinstance(plan_payload, Mapping) or not isinstance(ir_payload, Mapping):
        raise ScanRequestError(
            "SCAN_PLAN_MISMATCH", "IR 扫描缺少 PLAN/IR 冻结快照", field="plan"
        )
    try:
        plan_result = validate_plan(dict(plan_payload), mode="ir")
        ir_result = validate_ir(dict(ir_payload), plan=plan_result.normalized_plan)
    except StrategyContractViolation as exc:
        raise ScanRequestError(
            exc.code,
            exc.message,
            status_code=exc.status_code,
            **exc.context,
        ) from exc

    plan = plan_result.normalized_plan
    ir = ir_result.normalized_ir
    _require_snapshot_hashes(raw, plan_result.plan_hash, ir_result.compiled_hash)
    symbols, evaluation, execution = _plan_shape(plan)
    _require_plan_request_match(raw, symbols, evaluation, execution)

    schema_value = ir.get("params_schema")
    schema = dict(schema_value) if isinstance(schema_value, Mapping) else {}
    fields = scannable_int_fields(schema)
    if not fields:
        raise ScanRequestError(
            "SCAN_NO_SCANNABLE_PARAMS",
            "该 IR 策略没有可扫描的整数参数",
            strategy_id=raw.get("strategy_id"),
            strategy_version=raw.get("strategy_version"),
        )
    grid = normalize_int_grid(raw.get("grid"), schema)
    _reject_shadowed_params(ir, grid)
    base_params = _base_params(ir, raw, schema, plan)
    combos = param_combinations(grid)
    if len(combos) > MAX_CANDIDATES:
        raise ScanRequestError(
            "SCAN_TOO_MANY_CANDIDATES",
            f"候选数 {len(combos)} 超过上限 {MAX_CANDIDATES}",
            candidate_count=len(combos),
        )

    start_date = optional_date(raw.get("start_date"), "start_date")
    end_date = optional_date(raw.get("end_date"), "end_date")
    if start_date and end_date and start_date > end_date:
        raise ScanRequestError("SCAN_GRID_INVALID", "起始日期不能晚于结束日期")

    # IR 无信号周期维度：行的 signal_interval 只作展示，取 PLAN 最短评估周期。
    shortest = min(evaluation, key=timeframe_minutes)
    candidates = tuple(
        ScanCandidate(
            candidate_index=index,
            signal_interval=shortest,
            params={**base_params, **combo},
        )
        for index, combo in enumerate(combos)
    )
    return (
        ScanPlan(
            symbols=tuple(symbols),
            signal_intervals=tuple(evaluation),
            execution_interval=execution,
            # INV-S10-08：IR 指标序列不接后复权，扫描固定 none，忽略请求值。
            roll_adjust="none",
            grid=grid,
            candidates=candidates,
            initial_capital=positive_decimal(
                raw.get("initial_capital"), "initial_capital", Decimal("1000000")
            ),
            risk_per_trade_pct=risk_pct(raw.get("risk_per_trade_pct")),
            stop_multiplier=positive_decimal(
                raw.get("stop_multiplier"), "stop_multiplier", Decimal("2")
            ),
            start_date=start_date,
            end_date=end_date,
            strategy_code="",
            strategy_name=str(raw.get("strategy_name") or ""),
            code_hash="",
            strategy_id=str(raw.get("strategy_id") or "") or None,
            strategy_version=optional_int(raw.get("strategy_version")),
            plan=plan,
            ir=ir,
        ),
        ir_result,
    )


def _plan_shape(plan: Mapping[str, Any]) -> tuple[list[str], list[str], str]:
    universe = plan["universe"]
    timeframes = plan["timeframes"]
    assert isinstance(universe, Mapping) and isinstance(timeframes, Mapping)
    symbols = [str(symbol) for symbol in universe["symbols"]]
    evaluation = [str(tf) for tf in timeframes["evaluation"]]
    return symbols, evaluation, str(timeframes["execution"])


def _require_snapshot_hashes(
    raw: Mapping[str, Any], plan_hash: str, compiled_hash: str
) -> None:
    expected_plan = str(raw.get("plan_hash") or "")
    if expected_plan and expected_plan != plan_hash:
        raise ScanRequestError(
            "PLAN_HASH_MISMATCH", "PLAN 快照与版本 hash 不一致"
        )
    expected_compiled = str(raw.get("compiled_hash") or "")
    if expected_compiled and expected_compiled != compiled_hash:
        raise ScanRequestError(
            "IR_SNAPSHOT_MISMATCH", "IR 快照与版本 compiled_hash 不一致"
        )


def _require_plan_request_match(
    raw: Mapping[str, Any],
    symbols: list[str],
    evaluation: list[str],
    execution: str,
) -> None:
    """请求必须显式携带品种/周期且与 PLAN 严格一致；PLAN 是唯一执行真相。

    IR 扫描不能靠缺省值静默采用 PLAN：``symbols``/``signal_intervals``/
    ``execution_interval`` 缺失、空值或与 PLAN 不同（含顺序）一律 422，
    避免前端/调用方误以为覆盖生效。
    """
    requested_symbols = [str(item) for item in (raw.get("symbols") or [])]
    if not requested_symbols or requested_symbols != symbols:
        raise ScanRequestError(
            "SCAN_PLAN_MISMATCH",
            "请求品种必须显式携带且与 PLAN 冻结快照一致",
            field="symbols",
            expected=symbols,
            actual=requested_symbols,
        )
    requested_signals = [str(item) for item in (raw.get("signal_intervals") or [])]
    if not requested_signals or requested_signals != evaluation:
        raise ScanRequestError(
            "SCAN_PLAN_MISMATCH",
            "请求信号周期必须显式携带且与 PLAN 冻结快照一致",
            field="signal_intervals",
            expected=evaluation,
            actual=requested_signals,
        )
    raw_execution = raw.get("execution_interval")
    requested_execution = (
        str(raw_execution).strip() if raw_execution not in (None, "") else ""
    )
    if not requested_execution or requested_execution != execution:
        raise ScanRequestError(
            "SCAN_PLAN_MISMATCH",
            "请求执行周期必须显式携带且与 PLAN 冻结快照一致",
            field="execution_interval",
            expected=execution,
            actual=requested_execution,
        )


def _reject_shadowed_params(
    ir: Mapping[str, Any], grid: Mapping[str, tuple[int, ...]]
) -> None:
    """INV-S10-12：网格字段被规则 params 覆盖时 422，不静默跑无效扫描。"""
    rules_value = ir.get("rules")
    rules = rules_value if isinstance(rules_value, list) else []
    shadowed: dict[str, list[str]] = {}
    for name in sorted(grid):
        for rule in rules:
            if not isinstance(rule, Mapping):
                continue
            rule_params = rule.get("params")
            if isinstance(rule_params, Mapping) and name in rule_params:
                shadowed.setdefault(name, []).append(str(rule.get("id")))
    if shadowed:
        name = sorted(shadowed)[0]
        raise ScanRequestError(
            "SCAN_PARAM_SHADOWED",
            f"参数 {name} 被规则 {shadowed[name][0]} 的 params 覆盖，扫描不会生效",
            param=name,
            rule_ids=shadowed[name],
            params=sorted(shadowed),
        )


def _base_params(
    ir: Mapping[str, Any],
    raw: Mapping[str, Any],
    schema: Mapping[str, Any],
    plan: Mapping[str, Any],
) -> dict[str, Any]:
    """候选基础参数 = 版本 ``ir.params`` + 请求 ``params``（剔除系统保留 risk）。"""
    base = dict(ir.get("params") or {}) if isinstance(ir.get("params"), Mapping) else {}
    request_params = raw.get("params")
    if isinstance(request_params, Mapping):
        base.update({str(key): value for key, value in request_params.items()})
    base.pop("risk", None)
    unknown = sorted(set(base) - set(schema))
    if unknown:
        raise ScanRequestError(
            "SCAN_GRID_INVALID",
            f"参数 {unknown[0]} 不在策略参数定义中",
            param=unknown[0],
        )
    # 与候选同口径预检一次：请求覆盖值的类型/min/max 在投递前就 fail-closed。
    probe = copy.deepcopy(dict(ir))
    probe["params"] = dict(base)
    try:
        validate_ir(probe, plan=dict(plan))
    except StrategyContractViolation as exc:
        raise ScanRequestError(
            "SCAN_GRID_INVALID", f"参数校验失败：{exc.message}"
        ) from exc
    return base


# ---- 候选执行 ----


def _execute_candidate(
    plan: ScanPlan,
    inputs: IrBacktestInputs,
    cost_model: CostModel,
    candidate: ScanCandidate,
    check: CancelCheck,
) -> dict[str, Any]:
    """深拷贝基础 IR → 合并候选 params → ``IrBacktestEngine`` → 指标行。"""
    if plan.plan is None or plan.ir is None:
        raise ValidationError("IR 扫描缺少 PLAN/IR 快照")
    candidate_ir = copy.deepcopy(plan.ir)
    merged = dict(candidate_ir.get("params") or {})
    merged.update(candidate.params)
    merged.pop("risk", None)
    candidate_ir["params"] = merged
    try:
        validated = validate_ir(candidate_ir, plan=plan.plan)
    except StrategyContractViolation as exc:
        raise ValidationError(f"候选参数非法：{exc.message}") from exc

    runtime = IrRuntime(
        instance_id=f"scan-{candidate.candidate_index}",
        ir=validated.normalized_ir,
        plan=plan.plan,
        bars=inputs.bars,
        instruments=inputs.instruments,
        initial_capital=plan.initial_capital,
        risk_per_trade_pct=plan.risk_per_trade_pct,
        cost_model=cost_model,
        lookahead_check=True,
    )
    engine = IrBacktestEngine(
        runtime, inputs.bars, roll_book=inputs.roll_book, roll_mode="auto"
    )
    result = engine.run(cancel_check=check)
    metrics = compute_instance_metrics(
        result.equity_curve,
        result.trades,
        plan.initial_capital,
        risk_budget_per_trade=plan.initial_capital * plan.risk_per_trade_pct,
    )
    return candidate_result_row(candidate, plan.execution_interval, metrics)


def _cancel_checker(
    exec_timeout_seconds: float | None, cancel_event: threading.Event | None
) -> CancelCheck:
    """超时/关闭检查：抛异常而非返回 False，避免候选异常处理吞掉整批信号。"""
    deadline = (
        None
        if exec_timeout_seconds is None
        else monotonic() + max(0.1, float(exec_timeout_seconds))
    )

    def check() -> bool:
        if cancel_event is not None and cancel_event.is_set():
            raise ScanExecutionCancelled("IR 扫描被 worker 停止")
        if deadline is not None and monotonic() >= deadline:
            raise ScanExecutionTimeout("IR 扫描执行超过预算")
        return False

    return check


__all__ = [
    "execute_ir_scan",
    "normalize_ir_scan",
    "prepare_ir_scan",
    "run_ir_scan",
    "scan_ir_candidates",
]
