"""STRATEGY_PLAN v1 契约：校验、规范化与 ``plan_hash``。

PLAN 是版本级展示/报告契约，**不参与执行**（INV-PLAN-03/07/08）。本模块只做
纯校验，不读写 DB，也不依赖运行时：

- 顶层固定 ``schema_version/source/universe/timeframes/rules``，未知字段一律拒绝
  （additionalProperties=false），防止把 conditions/actions/state_machine/params
  误当 IR 执行；
- ``universe`` 接受 static ``{"mode":"symbols","symbols":[...]}``（symbol 必须
  已注册且不是无行情源品种）或 auto ``{"mode":"auto_turnover",...}``（见
  ``domain/universe/policy.py``；默认值显式物化、auto/static 严格互斥）；
- ``execution`` ∈ {1m,3m,5m,15m} 且不大于 ``min(evaluation)``；
- 规则 ``id`` 全局唯一并匹配 ``^[a-z][a-z0-9_]{1,63}$``，每条规则只允许
  ``id/name/summary/execution``；
- CODE 的 PLAN rule id 必须与 ``code.entrypoints`` key 一一对应（调用方传
  ``entrypoints``；不传只给 warning，不阻断）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ....common.instrument_registry import NO_SOURCE_SYMBOLS, known_symbols
from ..strategy_contract import (
    EXECUTION_MODES,
    EXECUTION_TIMEFRAMES,
    MAX_RULES,
    PLAN_SCHEMA_VERSION,
    RULE_ID_PATTERN,
    SUPPORTED_TIMEFRAMES,
    StrategyContractViolation,
    expect_array,
    expect_int,
    expect_object,
    expect_string,
    fail,
    json_pointer,
    require_keys,
    sha256_hex,
    timeframe_minutes,
)
from ..universe.policy import (
    AUTO_ONLY_UNIVERSE_KEYS,
    STATIC_UNIVERSE_KEYS,
    UNIVERSE_MODE_AUTO_TURNOVER,
    UNIVERSE_MODE_SYMBOLS,
    is_auto_universe,
    normalize_auto_universe,
)

PLAN_TOP_KEYS = frozenset({"schema_version", "source", "universe", "timeframes", "rules"})
PLAN_RULE_KEYS = frozenset({"id", "name", "summary", "execution"})
PLAN_EXECUTION_KEYS = frozenset({"timeframe", "mode"})
PLAN_SOURCES = ("form_generated", "custom_code")
PLAN_MODES = ("ir", "custom_code")

_RULE_ID_RE = re.compile(RULE_ID_PATTERN)
_KNOWN_SYMBOLS = {symbol.lower(): symbol for symbol in known_symbols()}
_NO_SOURCE = {symbol.upper() for symbol in NO_SOURCE_SYMBOLS}


@dataclass(frozen=True)
class PlanValidation:
    """PLAN 校验结果（全部为规范化后的纯数据，可直接落库/返回）。"""

    normalized_plan: dict[str, Any]
    plan_hash: str
    warnings: list[dict[str, Any]]
    required_data: list[dict[str, str]]
    universe_policy: dict[str, Any] | None = None
    policy_hash: str | None = None
    dynamic_required_data: bool = False

    @property
    def rule_ids(self) -> list[str]:
        return [str(rule["id"]) for rule in self.normalized_plan["rules"]]


def normalize_symbol(symbol: object, path: str, *, code: str = "PLAN_UNIVERSE_INVALID") -> str:
    """symbol → 注册表标准写法；未注册/无行情源一律拒绝。"""
    if not isinstance(symbol, str) or not symbol.strip():
        fail(code, "品种必须是非空字符串", path)
    key = symbol.strip().lower()
    canonical = _KNOWN_SYMBOLS.get(key)
    if canonical is None:
        fail(code, f"品种 {symbol!r} 未注册", path, symbol=symbol)
    if canonical.upper() in _NO_SOURCE:
        fail(code, f"品种 {canonical} 无行情源，不能用于策略", path, symbol=canonical)
    return canonical


def validate_universe(
    value: object,
    path: str = "/universe",
    *,
    code: str = "PLAN_UNIVERSE_INVALID",
    symbol_code: str | None = None,
) -> dict[str, Any]:
    """校验并规范化 universe：static symbols 或 auto_turnover。

    ``code`` 用于 static 结构错误，``symbol_code`` 用于 static 未知/无行情源品种
    （IR 复用本函数时分别映射到 IR_INVALID / IR_REFERENCE_UNKNOWN）。auto policy
    的结构/组/窗口/金额错误统一用设计 §2 的 ``UNIVERSE_*`` 码（与 PLAN/IR 无关）。
    """
    if isinstance(value, list):
        raw: dict[str, Any] = {"mode": UNIVERSE_MODE_SYMBOLS, "symbols": value}
    else:
        raw = expect_object(value, path, code=code)
    mode = raw.get("mode")
    if mode == UNIVERSE_MODE_AUTO_TURNOVER:
        # auto 的 422 码固定为 UNIVERSE_POLICY_INVALID / GROUP / WINDOW / THRESHOLD。
        return normalize_auto_universe(raw, path)
    if mode != UNIVERSE_MODE_SYMBOLS:
        fail(
            "UNIVERSE_POLICY_INVALID",
            "universe.mode 只允许 symbols 或 auto_turnover",
            json_pointer(path, "mode"),
            mode=mode,
        )
    # static：严格禁止任何 auto 字段（互斥）与未知字段；合法输入规范化/哈希不变。
    auto_fields = sorted(set(raw) & AUTO_ONLY_UNIVERSE_KEYS)
    if auto_fields:
        fail(
            "UNIVERSE_POLICY_INVALID",
            f"symbols 模式禁止 auto 字段：{', '.join(auto_fields)}",
            json_pointer(path, auto_fields[0]),
            extra=auto_fields,
        )
    extra = sorted(set(raw) - STATIC_UNIVERSE_KEYS)
    if extra:
        fail(
            "UNIVERSE_POLICY_INVALID",
            f"symbols 模式不支持字段：{', '.join(extra)}",
            json_pointer(path, extra[0]),
            extra=extra,
        )
    symbols = expect_array(
        raw.get("symbols"),
        json_pointer(path, "symbols"),
        code=code,
        min_length=1,
    )
    normalized: list[str] = []
    seen: set[str] = set()
    for index, symbol in enumerate(symbols):
        canonical = normalize_symbol(
            symbol,
            json_pointer(json_pointer(path, "symbols"), index),
            code=symbol_code or code,
        )
        if canonical not in seen:
            seen.add(canonical)
            normalized.append(canonical)
    return {"mode": "symbols", "symbols": normalized}


CODE_EXECUTION_TIMEFRAMES: tuple[str, ...] = EXECUTION_TIMEFRAMES + ("30m",)


def validate_timeframes(
    value: object,
    path: str = "/timeframes",
    *,
    code: str = "PLAN_TIMEFRAME_INVALID",
    evaluation_code: str | None = None,
    execution_code: str | None = None,
    execution_timeframes: tuple[str, ...] = EXECUTION_TIMEFRAMES,
) -> dict[str, Any]:
    """校验 timeframes：execution 白名单 + evaluation 非空 + execution ≤ min(evaluation)。

    IR 复用时 ``code=IR_INVALID``、``evaluation_code=IR_TIMEFRAME_UNSUPPORTED``、
    ``execution_code=IR_EXECUTION_TIMEFRAME_INVALID``（错误码按设计 §8.4）。
    ``execution_timeframes`` 允许调用方放宽白名单：CODE custom_code 额外允许
    30m（回测引擎已支持 30m/60m）；IR 与模板默认仍只到 15m。
    """
    eval_code = evaluation_code or code
    exec_code = execution_code or code
    obj = expect_object(value, path, code=code)
    require_keys(obj, ("execution", "evaluation"), path, code=code)
    execution = expect_string(obj.get("execution"), json_pointer(path, "execution"), code=code)
    if execution not in execution_timeframes:
        fail(
            exec_code,
            f"执行周期 {execution!r} 不受支持，只允许 {', '.join(execution_timeframes)}",
            json_pointer(path, "execution"),
        )
    raw_evaluation = expect_array(
        obj.get("evaluation"),
        json_pointer(path, "evaluation"),
        code=code,
        min_length=1,
    )
    evaluation: list[str] = []
    for index, item in enumerate(raw_evaluation):
        interval = expect_string(
            item,
            json_pointer(json_pointer(path, "evaluation"), index),
            code=eval_code,
        )
        if interval not in SUPPORTED_TIMEFRAMES:
            fail(
                eval_code,
                f"评估周期 {interval!r} 不受支持，只允许 {', '.join(SUPPORTED_TIMEFRAMES)}",
                json_pointer(json_pointer(path, "evaluation"), index),
            )
        if interval not in evaluation:
            evaluation.append(interval)
    shortest = min(timeframe_minutes(item) for item in evaluation)
    if timeframe_minutes(execution) > shortest:
        fail(
            exec_code,
            "执行周期不能大于最短评估周期",
            json_pointer(path, "execution"),
            execution=execution,
            shortest=min(evaluation, key=timeframe_minutes),
        )
    return {"execution": execution, "evaluation": evaluation}


def validate_plan(
    plan: object,
    *,
    mode: str = "ir",
    entrypoints: list[str] | dict[str, Any] | None = None,
) -> PlanValidation:
    """校验 PLAN v1 并返回规范化结果、hash、warnings 与所需数据清单。

    ``mode`` 只用于入口一致性：``custom_code`` 时 PLAN rule id 集合必须等于
    ``entrypoints`` key 集合；``ir`` 模式的一致性由 ``ir/validate`` 负责。
    """
    if mode not in PLAN_MODES:
        fail("PLAN_INVALID", "mode 只能是 ir 或 custom_code", "/mode")
    obj = expect_object(plan, "", code="PLAN_INVALID", allowed=PLAN_TOP_KEYS)
    if "schema_version" not in obj:
        fail("PLAN_INVALID", "缺少 schema_version", "/schema_version")
    schema_version = expect_int(obj["schema_version"], "/schema_version", code="PLAN_INVALID")
    if schema_version != PLAN_SCHEMA_VERSION:
        fail(
            "PLAN_SCHEMA_VERSION_UNSUPPORTED",
            f"不支持的 PLAN schema_version {schema_version}",
            "/schema_version",
            schema_version=schema_version,
        )
    source = expect_string(obj.get("source"), "/source", code="PLAN_INVALID")
    if source not in PLAN_SOURCES:
        fail("PLAN_INVALID", f"source 只能是 {'/'.join(PLAN_SOURCES)}", "/source")

    warnings: list[dict[str, Any]] = []
    expected_source = "custom_code" if mode == "custom_code" else "form_generated"
    if source != expected_source:
        warnings.append(
            {
                "code": "PLAN_SOURCE_MODE_MISMATCH",
                "message": f"source={source} 与 mode={mode} 不一致（只影响展示，不阻断）",
                "path": "/source",
            }
        )

    universe = validate_universe(obj.get("universe"), "/universe")
    timeframes = validate_timeframes(
        obj.get("timeframes"),
        "/timeframes",
        execution_timeframes=CODE_EXECUTION_TIMEFRAMES if mode == "custom_code" else EXECUTION_TIMEFRAMES,
    )

    raw_rules = expect_array(obj.get("rules"), "/rules", code="PLAN_INVALID", min_length=1, max_length=MAX_RULES)
    rules: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for index, raw_rule in enumerate(raw_rules):
        rule_path = json_pointer("/rules", index)
        rule = expect_object(raw_rule, rule_path, code="PLAN_INVALID", allowed=PLAN_RULE_KEYS)
        require_keys(rule, ("id", "name", "summary", "execution"), rule_path, code="PLAN_INVALID")
        rule_id = expect_string(rule.get("id"), json_pointer(rule_path, "id"), code="PLAN_INVALID")
        if not _RULE_ID_RE.match(rule_id):
            fail(
                "PLAN_INVALID",
                "规则 ID 必须匹配 ^[a-z][a-z0-9_]{1,63}$",
                json_pointer(rule_path, "id"),
            )
        if rule_id in seen_ids:
            fail(
                "PLAN_DUPLICATE_RULE_ID",
                f"规则 ID {rule_id!r} 重复",
                json_pointer(rule_path, "id"),
                rule_id=rule_id,
            )
        seen_ids.add(rule_id)
        name = expect_string(rule.get("name"), json_pointer(rule_path, "name"), code="PLAN_INVALID", max_length=40)
        summary = expect_string(
            rule.get("summary"),
            json_pointer(rule_path, "summary"),
            code="PLAN_INVALID",
            max_length=500,
        )
        execution = expect_object(
            rule.get("execution"),
            json_pointer(rule_path, "execution"),
            code="PLAN_INVALID",
            allowed=PLAN_EXECUTION_KEYS,
        )
        require_keys(
            execution,
            ("timeframe", "mode"),
            json_pointer(rule_path, "execution"),
            code="PLAN_INVALID",
        )
        rule_execution = expect_string(
            execution.get("timeframe"),
            json_pointer(json_pointer(rule_path, "execution"), "timeframe"),
            code="PLAN_INVALID",
        )
        if rule_execution != timeframes["execution"]:
            fail(
                "PLAN_TIMEFRAME_INVALID",
                "规则执行周期必须等于顶层 timeframes.execution",
                json_pointer(json_pointer(rule_path, "execution"), "timeframe"),
                rule_id=rule_id,
            )
        rule_mode = expect_string(
            execution.get("mode"),
            json_pointer(json_pointer(rule_path, "execution"), "mode"),
            code="PLAN_INVALID",
        )
        if rule_mode not in EXECUTION_MODES:
            fail(
                "PLAN_INVALID",
                "execution.mode 只允许 next_open",
                json_pointer(json_pointer(rule_path, "execution"), "mode"),
                rule_id=rule_id,
            )
        rules.append(
            {
                "id": rule_id,
                "name": name,
                "summary": summary,
                "execution": {"timeframe": rule_execution, "mode": rule_mode},
            }
        )

    normalized = {
        "schema_version": PLAN_SCHEMA_VERSION,
        "source": source,
        "universe": universe,
        "timeframes": timeframes,
        "rules": rules,
    }
    _check_entrypoints(rules, mode=mode, entrypoints=entrypoints, warnings=warnings)
    auto_policy = dict(universe) if is_auto_universe(universe) else None
    return PlanValidation(
        normalized_plan=normalized,
        plan_hash=sha256_hex(normalized),
        warnings=warnings,
        required_data=required_data(normalized),
        universe_policy=auto_policy,
        policy_hash=sha256_hex(universe),
        dynamic_required_data=auto_policy is not None,
    )


def _check_entrypoints(
    rules: list[dict[str, Any]],
    *,
    mode: str,
    entrypoints: list[str] | dict[str, Any] | None,
    warnings: list[dict[str, Any]],
) -> None:
    """CODE：PLAN rule id 集合 = entrypoint key 集合（INV-PLAN-05）。"""
    if mode != "custom_code":
        return
    if entrypoints is None:
        warnings.append(
            {
                "code": "PLAN_ENTRYPOINTS_NOT_PROVIDED",
                "message": "未提供 code.entrypoints，无法校验 PLAN 与代码入口一致性",
                "path": "/rules",
            }
        )
        return
    entries = list(entrypoints) if isinstance(entrypoints, dict) else list(entrypoints)
    plan_ids = {str(rule["id"]) for rule in rules}
    entry_ids = {str(item) for item in entries}
    if plan_ids != entry_ids:
        fail(
            "PLAN_RULE_MISMATCH",
            "PLAN 规则与代码入口不一致",
            "/rules",
            missing=sorted(plan_ids - entry_ids),
            extra=sorted(entry_ids - plan_ids),
        )


def dynamic_required_data(plan: dict[str, Any]) -> bool:
    """auto PLAN 的 required_data 为空但语义是动态全量，调用方不得当“无需数据”。"""
    universe = plan.get("universe") if isinstance(plan, dict) else None
    return is_auto_universe(universe)


def required_data(plan: dict[str, Any]) -> list[dict[str, str]]:
    """PLAN 所需数据 = universe × (evaluation ∪ execution)，顺序稳定。

    auto_turnover 返回 ``[]``，同时 ``dynamic_required_data(plan)`` 为真；调用方
    必须按动态全量处理（不得把空列表当无需行情）。
    """
    if dynamic_required_data(plan):
        return []
    symbols = [str(item) for item in plan["universe"]["symbols"]]
    timeframes = list(plan["timeframes"]["evaluation"])
    execution = str(plan["timeframes"]["execution"])
    if execution not in timeframes:
        timeframes.append(execution)
    return [{"symbol": symbol, "timeframe": timeframe} for symbol in symbols for timeframe in timeframes]


def plan_rule_ids(plan: dict[str, Any]) -> list[str]:
    """取规范化 PLAN 的规则 ID（按声明顺序）。"""
    return [str(rule["id"]) for rule in plan.get("rules", [])]


__all__ = [
    "PLAN_MODES",
    "PLAN_RULE_KEYS",
    "PLAN_SOURCES",
    "PLAN_TOP_KEYS",
    "PlanValidation",
    "StrategyContractViolation",
    "dynamic_required_data",
    "normalize_symbol",
    "plan_rule_ids",
    "required_data",
    "validate_plan",
    "validate_timeframes",
    "validate_universe",
]
