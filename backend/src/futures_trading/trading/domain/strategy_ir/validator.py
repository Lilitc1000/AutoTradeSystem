"""Strategy IR v1 契约：结构校验、引用校验、规范化与 ``compiled_hash``。

本模块是 IR 语义的唯一真相源（INV-IR-01～13），只做纯函数校验：

- 条件树只允许 ``AND/OR/NOT/CMP`` 与白名单指标，禁止表达式字符串/eval；
- 条件叶子必须显式声明 ``tf``，规则 ``timeframes`` 必须精确等于「条件叶子 +
  状态机转移条件 + 动作 stop/take_profit 引用 + evaluate_on」的并集；
- 执行周期 ∈ {1m,3m,5m,15m} 且不大于最短评估周期；``mode`` 仅 ``next_open``，
  **不设 TTL**（出现 ttl/wait/expire 类字段直接 422）；
- 条件树深度 ≤8、节点 ≤200、单规则指标引用 ≤64；
- ``position_policy.reverse/stack/adopt_external`` v1 只允许 false；
- IR 与 PLAN 的 rule id/universe/timeframes 必须一致（INV-PLAN-05）。

本模块不实现运行时求值（三值逻辑在运行时层），也不读写 DB。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from ..strategy_contract import (
    ACTION_TYPES,
    BAR_FIELDS,
    CMP_OPS,
    CONDITION_OPS,
    EXECUTION_MODES,
    FLAT_STATE,
    FORBIDDEN_STATE_NAMES,
    INDICATOR_NAMES,
    IR_SCHEMA_VERSION,
    MAX_CONDITION_DEPTH,
    MAX_CONDITION_NODES,
    MAX_RULE_INDICATOR_REFS,
    MAX_RULES,
    OPERAND_KINDS,
    POSITION_FIELDS,
    RULE_ID_PATTERN,
    STOP_KINDS,
    SUPPORTED_TIMEFRAMES,
    TAKE_PROFIT_KINDS,
    TRADE_ACTION_TYPES,
    StrategyContractViolation,
    as_decimal,
    expect_array,
    expect_bool,
    expect_int,
    expect_object,
    expect_string,
    fail,
    is_int,
    json_pointer,
    require_keys,
    sha256_hex,
    timeframe_minutes,
)
from ..strategy_plan.validator import (
    normalize_symbol,
    required_data,
    validate_timeframes,
    validate_universe,
)
from ..universe.policy import is_auto_universe
from .presets import expand_stage

IR_TOP_KEYS = frozenset(
    {
        "schema_version",
        "meta",
        "universe",
        "timeframes",
        "params_schema",
        "params",
        "stage",
        "rules",
        "position_policy",
        "risk",
    }
)
IR_RULE_KEYS = frozenset(
    {
        "id",
        "enabled",
        "symbols",
        "timeframes",
        "evaluate_on",
        "conditions",
        "state_machine",
        "actions",
        "execution",
        "cooldown",
        "params",
    }
)
IR_EXECUTION_KEYS = frozenset({"mode", "max_slippage_ticks"})
IR_COOLDOWN_KEYS = frozenset({"after_open_bars", "after_close_bars", "scope"})
IR_POSITION_POLICY_KEYS = frozenset({"ownership", "reverse", "stack", "adopt_external", "max_open_per_symbol"})
IR_RISK_KEYS = frozenset({"per_trade_pct", "stop_multiplier", "max_symbol_margin_pct", "max_total_margin_pct"})
IR_META_KEYS = frozenset({"name", "description", "tags"})
IR_STAGE_KEYS = frozenset({"preset", "preset_version", "params"})
PARAM_FIELD_KEYS = frozenset(
    {"label", "title", "type", "default", "min", "max", "options", "group", "unit", "step", "description"}
)
PARAM_TYPES = ("int", "number", "float", "string", "bool", "enum")
_TTL_HINTS = ("ttl", "wait", "expire", "timeout_seconds", "max_age")

# 指标参数白名单：未知键/越界一律 422，运行时不得截断。
_INDICATOR_PARAMS: dict[str, dict[str, Any]] = {
    "sma": {"required": ("period",), "allowed": frozenset({"period"})},
    "ema": {"required": ("period",), "allowed": frozenset({"period"})},
    "atr": {"required": ("period",), "allowed": frozenset({"period"})},
    "rsi": {"required": ("period",), "allowed": frozenset({"period"})},
    "volume_ma": {"required": ("period",), "allowed": frozenset({"period"})},
    "macd": {"required": ("fast", "slow"), "allowed": frozenset({"fast", "slow", "signal"})},
    "boll": {"required": ("period",), "allowed": frozenset({"period", "std", "band"})},
}
_BOLL_BANDS = ("upper", "middle", "lower")
_RULE_ID_RE = re.compile(RULE_ID_PATTERN)


@dataclass(frozen=True)
class IrValidation:
    """IR 校验/编译结果；``normalized_ir`` 可直接保存为版本快照。"""

    normalized_ir: dict[str, Any]
    compiled_hash: str
    plan_hash: str | None
    warnings: list[dict[str, Any]]
    required_data: list[dict[str, str]]
    preset_ref: dict[str, Any] | None = None
    universe_policy: dict[str, Any] | None = None
    policy_hash: str | None = None
    dynamic_required_data: bool = False

    @property
    def rule_ids(self) -> list[str]:
        return [str(rule["id"]) for rule in self.normalized_ir["rules"]]


@dataclass
class _RuleContext:
    """单条规则的引用收集器：用于精确校验 timeframes 并集与指标上限。"""

    rule_id: str
    path: str
    timeframes: set[str]
    params_schema: dict[str, Any]
    top_params: dict[str, Any]
    warnings: list[dict[str, Any]]
    used_params: set[str] = field(default_factory=set)
    used_timeframes: set[str] = field(default_factory=set)
    node_count: int = 0
    indicator_refs: int = 0
    has_action: bool = False


def validate_ir(
    ir: object,
    *,
    plan: dict[str, Any] | None = None,
    params_schema: dict[str, Any] | None = None,
) -> IrValidation:
    """校验 IR v1；``plan`` 为已经过 ``validate_plan`` 的规范化 PLAN。"""
    obj = expect_object(ir, "", code="IR_INVALID", allowed=IR_TOP_KEYS)
    if "schema_version" not in obj:
        fail("IR_INVALID", "缺少 schema_version", "/schema_version")
    schema_version = expect_int(obj["schema_version"], "/schema_version", code="IR_INVALID")
    if schema_version != IR_SCHEMA_VERSION:
        fail(
            "IR_SCHEMA_VERSION_UNSUPPORTED",
            f"不支持的 IR schema_version {schema_version}",
            "/schema_version",
            schema_version=schema_version,
        )

    # IR 与 CODE 互斥：IR 本体不得出现代码/入口字段（additionalProperties=false
    # 已拦截，这里给出更明确的信息）。
    for forbidden in ("code", "source_code", "entrypoints"):
        if forbidden in obj:
            fail("IR_INVALID", "IR 版本不得包含代码/入口字段（不支持 IR+CODE 混合）", f"/{forbidden}")

    universe = validate_universe_field(obj.get("universe"), "/universe")
    timeframes = validate_timeframes_field(obj.get("timeframes"), "/timeframes")
    meta = _validate_meta(obj.get("meta"))

    schema = _validate_params_schema(obj.get("params_schema"))
    if params_schema is not None:
        external = _validate_params_schema(params_schema)
        if schema and schema != external:
            fail("IR_PARAM_INVALID", "IR 与请求中的 params_schema 不一致", "/params_schema")
        schema = schema or external
    top_params = _validate_params(obj.get("params"), schema, "/params")

    stage = obj.get("stage")
    preset_ref: dict[str, Any] | None = None
    if stage is not None:
        if "rules" in obj:
            fail("IR_INVALID", "stage 与 rules 不得同时提供（预设只做编译期展开）", "/stage")
        raw_rules, preset_ref = expand_stage(stage, evaluation_timeframes=timeframes["evaluation"])
        rules_source: list[Any] = raw_rules
    else:
        if "rules" not in obj:
            fail("IR_INVALID", "缺少 rules", "/rules")
        if not isinstance(obj["rules"], list):
            fail("IR_INVALID", "rules 必须是数组", "/rules")
        rules_source = obj["rules"]

    raw_rules = expect_array(rules_source, "/rules", code="IR_INVALID", min_length=1, max_length=MAX_RULES)
    position_policy = _validate_position_policy(obj.get("position_policy"))
    risk = _validate_risk(obj.get("risk"))

    warnings: list[dict[str, Any]] = []
    rules: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    all_used_params: set[str] = set()
    rule_timeframes: set[str] = set()
    for index, raw_rule in enumerate(raw_rules):
        normalized, used_params = _validate_rule(
            raw_rule,
            index=index,
            universe=universe,
            top_timeframes=timeframes,
            params_schema=schema,
            top_params=top_params,
            warnings=warnings,
        )
        rule_id = str(normalized["id"])
        if rule_id in seen_ids:
            fail(
                "IR_DUPLICATE_RULE_ID",
                f"规则 ID {rule_id!r} 重复",
                json_pointer(json_pointer("/rules", index), "id"),
                rule_id=rule_id,
            )
        seen_ids.add(rule_id)
        rules.append(normalized)
        all_used_params.update(used_params)
        rule_timeframes.update(normalized["timeframes"])

    evaluation = set(timeframes["evaluation"])
    if rule_timeframes != evaluation:
        fail(
            "IR_INVALID",
            "顶层 timeframes.evaluation 必须等于所有规则引用周期的并集",
            "/timeframes/evaluation",
            missing=sorted(evaluation - rule_timeframes, key=timeframe_minutes),
            extra=sorted(rule_timeframes - evaluation, key=timeframe_minutes),
        )

    for name in sorted(set(schema) - all_used_params):
        warnings.append(
            {
                "code": "IR_PARAM_UNUSED",
                "message": f"参数 {name!r} 已声明但未在条件/动作中引用（仅警告）",
                "path": json_pointer("/params_schema", name),
            }
        )

    normalized_ir: dict[str, Any] = {
        "schema_version": IR_SCHEMA_VERSION,
        "universe": universe,
        "timeframes": timeframes,
        "rules": rules,
        "position_policy": position_policy,
    }
    if meta is not None:
        normalized_ir["meta"] = meta
    if schema:
        normalized_ir["params_schema"] = schema
    if top_params:
        normalized_ir["params"] = top_params
    if risk is not None:
        normalized_ir["risk"] = risk

    plan_hash: str | None = None
    if plan is not None:
        _check_plan_consistency(normalized_ir, plan)
        plan_hash = sha256_hex(plan)

    auto_policy = dict(universe) if is_auto_universe(universe) else None
    return IrValidation(
        normalized_ir=normalized_ir,
        compiled_hash=sha256_hex(normalized_ir),
        plan_hash=plan_hash,
        warnings=warnings,
        required_data=_required_data(normalized_ir),
        preset_ref=preset_ref,
        universe_policy=auto_policy,
        policy_hash=sha256_hex(universe),
        dynamic_required_data=auto_policy is not None,
    )


# ------------------------------------------------------------------ 顶层字段
def validate_universe_field(value: object, path: str) -> dict[str, Any]:
    """IR universe 与 PLAN 同构；错误码映射为 IR_INVALID / IR_REFERENCE_UNKNOWN。"""
    return validate_universe(value, path, code="IR_INVALID", symbol_code="IR_REFERENCE_UNKNOWN")


def validate_timeframes_field(value: object, path: str) -> dict[str, Any]:
    """IR timeframes 与 PLAN 同构；错误码映射为设计 §8.4 的 IR_*。"""
    return validate_timeframes(
        value,
        path,
        code="IR_INVALID",
        evaluation_code="IR_TIMEFRAME_UNSUPPORTED",
        execution_code="IR_EXECUTION_TIMEFRAME_INVALID",
    )


def _validate_meta(value: object) -> dict[str, Any] | None:
    if value is None:
        return None
    obj = expect_object(value, "/meta", code="IR_INVALID", allowed=IR_META_KEYS)
    result: dict[str, Any] = {}
    if "name" in obj:
        result["name"] = expect_string(obj["name"], "/meta/name", code="IR_INVALID", max_length=100)
    if "description" in obj:
        result["description"] = expect_string(
            obj["description"], "/meta/description", code="IR_INVALID", allow_empty=True, max_length=2000
        )
    if "tags" in obj:
        tags = expect_array(obj["tags"], "/meta/tags", code="IR_INVALID", max_length=20)
        result["tags"] = [
            expect_string(tag, json_pointer("/meta/tags", index), code="IR_INVALID", max_length=32)
            for index, tag in enumerate(tags)
        ]
    return result


def _validate_position_policy(value: object) -> dict[str, Any]:
    obj = expect_object(value, "/position_policy", code="IR_INVALID", allowed=IR_POSITION_POLICY_KEYS)
    require_keys(obj, tuple(IR_POSITION_POLICY_KEYS), "/position_policy", code="IR_INVALID")
    ownership = expect_string(obj["ownership"], "/position_policy/ownership", code="IR_POLICY_UNSUPPORTED")
    if ownership != "open_rule":
        fail("IR_POLICY_UNSUPPORTED", "v1 仅支持 ownership=open_rule", "/position_policy/ownership")
    for key in ("reverse", "stack", "adopt_external"):
        enabled = expect_bool(obj[key], f"/position_policy/{key}", code="IR_INVALID")
        if enabled:
            fail(
                "IR_POLICY_UNSUPPORTED",
                f"v1 不允许 position_policy.{key}=true",
                f"/position_policy/{key}",
                policy=key,
            )
    max_open = expect_int(obj["max_open_per_symbol"], "/position_policy/max_open_per_symbol", code="IR_INVALID")
    if max_open != 1:
        fail("IR_POLICY_UNSUPPORTED", "v1 固定 max_open_per_symbol=1", "/position_policy/max_open_per_symbol")
    return {
        "ownership": "open_rule",
        "reverse": False,
        "stack": False,
        "adopt_external": False,
        "max_open_per_symbol": 1,
    }


def _validate_risk(value: object) -> dict[str, Any] | None:
    if value is None:
        return None
    obj = expect_object(value, "/risk", code="IR_INVALID", allowed=IR_RISK_KEYS)
    result: dict[str, Any] = {}
    for key in IR_RISK_KEYS:
        if key not in obj:
            continue
        parsed = as_decimal(obj[key])
        if parsed is None:
            fail("IR_INVALID", f"risk.{key} 必须是数值", f"/risk/{key}")
        if key == "stop_multiplier":
            if parsed <= 0:
                fail("IR_INVALID", "stop_multiplier 必须大于 0", f"/risk/{key}")
        elif parsed <= 0 or parsed > 1:
            fail("IR_INVALID", f"risk.{key} 必须在 (0,1] 区间", f"/risk/{key}")
        result[key] = obj[key]
    return result


# ------------------------------------------------------------------ 参数
def _validate_params_schema(value: object) -> dict[str, Any]:
    if value is None:
        return {}
    obj = expect_object(value, "/params_schema", code="IR_PARAM_INVALID")
    schema: dict[str, Any] = {}
    for name, raw_field in obj.items():
        path = json_pointer("/params_schema", name)
        field_obj = expect_object(raw_field, path, code="IR_PARAM_INVALID", allowed=PARAM_FIELD_KEYS)
        label = str(field_obj.get("label") or field_obj.get("title") or "").strip()
        if not label:
            fail("IR_PARAM_INVALID", "参数必须提供非空 label/title", path, key=name)
        param_type = str(field_obj.get("type", ""))
        if param_type not in PARAM_TYPES:
            fail("IR_PARAM_INVALID", f"不支持的参数类型 {param_type!r}", json_pointer(path, "type"))
        options = field_obj.get("options")
        if param_type == "enum":
            if not isinstance(options, list) or not options:
                fail("IR_PARAM_INVALID", "enum 参数必须提供非空 options", json_pointer(path, "options"))
            for index, option in enumerate(options):
                expect_string(option, json_pointer(json_pointer(path, "options"), index), code="IR_PARAM_INVALID")
        for bound in ("min", "max"):
            if bound in field_obj and as_decimal(field_obj[bound]) is None:
                fail("IR_PARAM_INVALID", f"{bound} 必须是数值", json_pointer(path, bound))
        if "min" in field_obj and "max" in field_obj:
            minimum = as_decimal(field_obj["min"])
            maximum = as_decimal(field_obj["max"])
            if minimum is not None and maximum is not None and minimum > maximum:
                fail("IR_PARAM_INVALID", "min 不能大于 max", path)
        if "step" in field_obj:
            step = as_decimal(field_obj["step"])
            if step is None or step <= 0:
                fail("IR_PARAM_INVALID", "step 必须大于 0", json_pointer(path, "step"))
        if "default" in field_obj:
            _validate_param_value(name, field_obj, field_obj["default"], json_pointer(path, "default"))
        schema[name] = dict(field_obj)
    return schema


def _validate_params(
    value: object,
    schema: dict[str, Any],
    path: str,
) -> dict[str, Any]:
    if value is None:
        return {}
    obj = expect_object(value, path, code="IR_PARAM_INVALID")
    for name, item in obj.items():
        if name not in schema:
            fail("IR_PARAM_INVALID", f"未知参数 {name!r}", json_pointer(path, name), key=name)
        _validate_param_value(name, schema[name], item, json_pointer(path, name))
    return dict(obj)


def _validate_param_value(name: str, field_obj: dict[str, Any], value: object, path: str) -> None:
    param_type = str(field_obj.get("type", ""))
    if param_type == "int":
        if not isinstance(value, int) or isinstance(value, bool):
            fail("IR_PARAM_INVALID", f"参数 {name} 必须是整数", path)
        number: Decimal | None = Decimal(value)
    elif param_type in ("number", "float"):
        number = as_decimal(value)
        if number is None:
            fail("IR_PARAM_INVALID", f"参数 {name} 必须是数值", path)
    elif param_type == "string":
        if not isinstance(value, str):
            fail("IR_PARAM_INVALID", f"参数 {name} 必须是字符串", path)
        number = None
    elif param_type == "bool":
        if not isinstance(value, bool):
            fail("IR_PARAM_INVALID", f"参数 {name} 必须是布尔值", path)
        number = None
    else:  # enum
        text = str(value)
        options = {str(option) for option in field_obj.get("options", [])}
        if text not in options:
            fail("IR_PARAM_INVALID", f"参数 {name} 不在枚举范围内", path, options=sorted(options))
        number = None
    if number is not None:
        minimum = as_decimal(field_obj.get("min"))
        maximum = as_decimal(field_obj.get("max"))
        if minimum is not None and number < minimum:
            fail("IR_PARAM_INVALID", f"参数 {name} 不能小于 {minimum}", path)
        if maximum is not None and number > maximum:
            fail("IR_PARAM_INVALID", f"参数 {name} 不能大于 {maximum}", path)


def _resolved_params(
    schema: dict[str, Any],
    top_params: dict[str, Any],
    rule_params: dict[str, Any],
    used: set[str],
    path: str,
) -> dict[str, Any]:
    """规则 params > 顶层 params > schema.default；被引用但无值即 422。"""
    resolved: dict[str, Any] = {}
    for name, field_obj in schema.items():
        if "default" in field_obj:
            resolved[name] = field_obj["default"]
    resolved.update(top_params)
    resolved.update(rule_params)
    for name in sorted(used):
        if name not in resolved:
            fail("IR_PARAM_INVALID", f"参数 {name!r} 缺少值且无默认值", path, key=name)
    return resolved


# ------------------------------------------------------------------ 规则
def _validate_rule(
    raw: object,
    *,
    index: int,
    universe: dict[str, Any],
    top_timeframes: dict[str, Any],
    params_schema: dict[str, Any],
    top_params: dict[str, Any],
    warnings: list[dict[str, Any]],
) -> tuple[dict[str, Any], set[str]]:
    path = json_pointer("/rules", index)
    obj = expect_object(raw, path, code="IR_INVALID", allowed=IR_RULE_KEYS)
    require_keys(
        obj,
        ("id", "timeframes", "evaluate_on", "conditions", "actions", "execution"),
        path,
        code="IR_INVALID",
    )
    rule_id = expect_string(obj.get("id"), json_pointer(path, "id"), code="IR_INVALID")
    if not _RULE_ID_RE.match(rule_id):
        fail("IR_INVALID", "规则 ID 必须匹配 ^[a-z][a-z0-9_]{1,63}$", json_pointer(path, "id"))
    enabled = expect_bool(obj.get("enabled", True), json_pointer(path, "enabled"), code="IR_INVALID")

    timeframes = _timeframe_list(
        obj.get("timeframes"),
        json_pointer(path, "timeframes"),
        allowed=set(top_timeframes["evaluation"]),
        allow_empty=False,
    )
    evaluate_on = _timeframe_list(
        obj.get("evaluate_on"),
        json_pointer(path, "evaluate_on"),
        allowed=set(timeframes),
        allow_empty=False,
    )
    ctx = _RuleContext(
        rule_id=rule_id,
        path=path,
        timeframes=set(timeframes),
        params_schema=params_schema,
        top_params=top_params,
        warnings=warnings,
    )

    conditions = _check_condition(obj.get("conditions"), json_pointer(path, "conditions"), ctx, depth=1)
    state_machine = None
    if "state_machine" in obj:
        state_machine = _check_state_machine(obj["state_machine"], json_pointer(path, "state_machine"), ctx)
    actions = _check_actions(obj.get("actions"), json_pointer(path, "actions"), ctx)
    if not ctx.has_action:
        fail("IR_INVALID", "规则必须至少包含一个动作（顶层或状态转移内）", json_pointer(path, "actions"))
    execution = _check_execution(obj.get("execution"), json_pointer(path, "execution"))
    cooldown = _check_cooldown(obj.get("cooldown"), json_pointer(path, "cooldown"))
    rule_params = _validate_params(obj.get("params"), params_schema, json_pointer(path, "params"))
    # 解析结果只用于缺值校验；值本身保留在顶层/规则 params 快照中。
    _resolved_params(
        params_schema,
        top_params,
        rule_params,
        ctx.used_params,
        json_pointer(path, "params"),
    )

    declared = set(timeframes)
    used = set(ctx.used_timeframes) | set(evaluate_on)
    if declared != used:
        fail(
            "IR_INVALID",
            "规则 timeframes 必须精确等于条件/状态机/动作 stop/take_profit/evaluate_on 的周期并集",
            json_pointer(path, "timeframes"),
            missing=sorted(declared - used, key=timeframe_minutes),
            extra=sorted(used - declared, key=timeframe_minutes),
        )

    symbols = _rule_symbols(obj.get("symbols"), json_pointer(path, "symbols"), universe)
    normalized: dict[str, Any] = {
        "id": rule_id,
        "enabled": enabled,
        "symbols": symbols,
        "timeframes": sorted(declared, key=timeframe_minutes),
        "evaluate_on": sorted(set(evaluate_on), key=timeframe_minutes),
        "conditions": conditions,
        "actions": actions,
        "execution": execution,
        "cooldown": cooldown,
        "params": rule_params,
    }
    if state_machine is not None:
        normalized["state_machine"] = state_machine
    return normalized, ctx.used_params


def _timeframe_list(
    value: object,
    path: str,
    *,
    allowed: set[str],
    allow_empty: bool,
) -> list[str]:
    items = expect_array(value, path, code="IR_INVALID", min_length=0 if allow_empty else 1)
    result: list[str] = []
    for index, item in enumerate(items):
        tf = expect_string(item, json_pointer(path, index), code="IR_TIMEFRAME_UNSUPPORTED")
        if tf not in SUPPORTED_TIMEFRAMES:
            fail(
                "IR_TIMEFRAME_UNSUPPORTED",
                f"周期 {tf!r} 不受支持",
                json_pointer(path, index),
                timeframe=tf,
            )
        if tf not in allowed:
            fail(
                "IR_REFERENCE_UNKNOWN",
                f"周期 {tf!r} 未在声明集合中",
                json_pointer(path, index),
                timeframe=tf,
            )
        if tf not in result:
            result.append(tf)
    return result


def _rule_symbols(value: object, path: str, universe: dict[str, Any]) -> list[str] | None:
    """规则级 symbols：null=继承动态/静态 universe；显式列表必须合法。

    - static universe：显式列表必须 ⊆ universe（保持既有语义）；
    - auto_turnover：``symbols: null`` 表示动态全量（未来成员自动纳入）；显式列表
      可为任意已注册且有行情源的品种（未来成员不在列表时规则自然只跑其子集，
      当前不在成员集合的品种由运行时门禁过滤）。
    """
    if value is None:
        return None
    items = expect_array(value, path, code="IR_INVALID", min_length=1)
    dynamic = is_auto_universe(universe)
    known = {symbol.lower(): symbol for symbol in universe.get("symbols", [])} if not dynamic else {}
    result: list[str] = []
    for index, item in enumerate(items):
        item_path = json_pointer(path, index)
        canonical: str | None
        if dynamic:
            canonical = normalize_symbol(item, item_path, code="IR_REFERENCE_UNKNOWN")
        else:
            if not isinstance(item, str) or not item.strip():
                fail("IR_INVALID", "规则品种必须是非空字符串", item_path)
            canonical = known.get(item.strip().lower())
            if canonical is None:
                fail(
                    "IR_REFERENCE_UNKNOWN",
                    f"规则品种 {item!r} 不在 universe 中",
                    item_path,
                    symbol=item,
                )
        if canonical not in result:
            result.append(canonical)
    return result


# ------------------------------------------------------------------ 条件树
def _check_condition(node: object, path: str, ctx: _RuleContext, *, depth: int) -> dict[str, Any]:
    if depth > MAX_CONDITION_DEPTH:
        fail(
            "IR_CONDITION_LIMIT_EXCEEDED",
            f"条件树深度不能超过 {MAX_CONDITION_DEPTH}",
            path,
            depth=depth,
        )
    ctx.node_count += 1
    if ctx.node_count > MAX_CONDITION_NODES:
        fail(
            "IR_CONDITION_LIMIT_EXCEEDED",
            f"条件树节点数不能超过 {MAX_CONDITION_NODES}",
            path,
            nodes=ctx.node_count,
        )
    obj = expect_object(node, path, code="IR_INVALID")
    op = expect_string(obj.get("op"), json_pointer(path, "op"), code="IR_INVALID")
    if op not in CONDITION_OPS:
        fail("IR_INVALID", f"条件节点 {op!r} 不在白名单（AND/OR/NOT/CMP）", json_pointer(path, "op"))
    if op in ("AND", "OR"):
        obj = expect_object(node, path, code="IR_INVALID", allowed=frozenset({"op", "args"}))
        args = expect_array(
            obj.get("args"),
            json_pointer(path, "args"),
            code="IR_INVALID",
            min_length=1,
        )
        normalized_args = [
            _check_condition(arg, json_pointer(json_pointer(path, "args"), index), ctx, depth=depth + 1)
            for index, arg in enumerate(args)
        ]
        return {"op": op, "args": normalized_args}
    if op == "NOT":
        obj = expect_object(node, path, code="IR_INVALID", allowed=frozenset({"op", "arg"}))
        if "arg" not in obj:
            fail("IR_INVALID", "NOT 必须提供 arg", json_pointer(path, "arg"))
        arg = _check_condition(obj["arg"], json_pointer(path, "arg"), ctx, depth=depth + 1)
        return {"op": "NOT", "arg": arg}
    # CMP
    obj = expect_object(node, path, code="IR_INVALID", allowed=frozenset({"op", "left", "cmp", "right"}))
    require_keys(obj, ("left", "cmp", "right"), path, code="IR_INVALID")
    cmp_op = expect_string(obj.get("cmp"), json_pointer(path, "cmp"), code="IR_INVALID")
    if cmp_op not in CMP_OPS:
        fail("IR_INVALID", f"不支持的比较运算 {cmp_op!r}", json_pointer(path, "cmp"))
    left = _check_operand(obj.get("left"), json_pointer(path, "left"), ctx)
    right = _check_operand(obj.get("right"), json_pointer(path, "right"), ctx)
    return {"op": "CMP", "left": left, "cmp": cmp_op, "right": right}


def _check_operand(operand: object, path: str, ctx: _RuleContext) -> dict[str, Any]:
    obj = expect_object(operand, path, code="IR_INVALID")
    kind = expect_string(obj.get("kind"), json_pointer(path, "kind"), code="IR_INVALID")
    if kind not in OPERAND_KINDS:
        fail("IR_INVALID", f"不支持的操数类型 {kind!r}", json_pointer(path, "kind"))
    if kind == "BAR_FIELD":
        obj = expect_object(operand, path, code="IR_INVALID", allowed=frozenset({"kind", "field", "tf", "offset"}))
        require_keys(obj, ("kind", "field", "tf"), path, code="IR_INVALID")
        field_name = expect_string(obj["field"], json_pointer(path, "field"), code="IR_INVALID")
        if field_name not in BAR_FIELDS:
            fail("IR_INVALID", f"不支持的 bar 字段 {field_name!r}", json_pointer(path, "field"))
        _use_timeframe(obj["tf"], json_pointer(path, "tf"), ctx)
        return {
            "kind": "BAR_FIELD",
            "field": field_name,
            "tf": str(obj["tf"]),
            "offset": _offset(obj.get("offset"), json_pointer(path, "offset")),
        }
    if kind == "INDICATOR":
        obj = expect_object(
            operand, path, code="IR_INVALID", allowed=frozenset({"kind", "name", "params", "tf", "offset"})
        )
        require_keys(obj, ("kind", "name", "tf"), path, code="IR_INVALID")
        name = expect_string(obj["name"], json_pointer(path, "name"), code="IR_INVALID")
        if name not in INDICATOR_NAMES:
            fail("IR_REFERENCE_UNKNOWN", f"未知指标 {name!r}", json_pointer(path, "name"), indicator=name)
        params = _check_indicator_params(name, obj.get("params", {}), json_pointer(path, "params"))
        _use_timeframe(obj["tf"], json_pointer(path, "tf"), ctx)
        ctx.indicator_refs += 1
        if ctx.indicator_refs > MAX_RULE_INDICATOR_REFS:
            fail(
                "IR_CONDITION_LIMIT_EXCEEDED",
                f"单规则指标引用不能超过 {MAX_RULE_INDICATOR_REFS}",
                path,
                refs=ctx.indicator_refs,
            )
        return {
            "kind": "INDICATOR",
            "name": name,
            "params": params,
            "tf": str(obj["tf"]),
            "offset": _offset(obj.get("offset"), json_pointer(path, "offset")),
        }
    if kind == "VOLUME_RATIO":
        obj = expect_object(operand, path, code="IR_INVALID", allowed=frozenset({"kind", "tf", "period"}))
        require_keys(obj, ("kind", "tf", "period"), path, code="IR_INVALID")
        _use_timeframe(obj["tf"], json_pointer(path, "tf"), ctx)
        period = expect_int(obj["period"], json_pointer(path, "period"), code="IR_PARAM_INVALID", minimum=2)
        ctx.indicator_refs += 1
        if ctx.indicator_refs > MAX_RULE_INDICATOR_REFS:
            fail("IR_CONDITION_LIMIT_EXCEEDED", "单规则指标引用超限", path)
        return {"kind": "VOLUME_RATIO", "tf": str(obj["tf"]), "period": period}
    if kind == "CONST":
        obj = expect_object(operand, path, code="IR_INVALID", allowed=frozenset({"kind", "value"}))
        require_keys(obj, ("kind", "value"), path, code="IR_INVALID")
        if as_decimal(obj["value"]) is None:
            fail("IR_INVALID", "CONST.value 必须是数值字符串/数字", json_pointer(path, "value"))
        return {"kind": "CONST", "value": obj["value"]}
    if kind == "PARAM":
        obj = expect_object(operand, path, code="IR_INVALID", allowed=frozenset({"kind", "name"}))
        require_keys(obj, ("kind", "name"), path, code="IR_INVALID")
        name = expect_string(obj["name"], json_pointer(path, "name"), code="IR_INVALID")
        if name not in ctx.params_schema:
            fail(
                "IR_REFERENCE_UNKNOWN",
                f"参数 {name!r} 未在 params_schema 中声明",
                json_pointer(path, "name"),
                key=name,
            )
        ctx.used_params.add(name)
        return {"kind": "PARAM", "name": name}
    # POSITION
    obj = expect_object(operand, path, code="IR_INVALID", allowed=frozenset({"kind", "field", "symbol"}))
    require_keys(obj, ("kind", "field", "symbol"), path, code="IR_INVALID")
    field_name = expect_string(obj["field"], json_pointer(path, "field"), code="IR_INVALID")
    if field_name not in POSITION_FIELDS:
        fail("IR_INVALID", f"不支持的持仓字段 {field_name!r}", json_pointer(path, "field"))
    symbol = expect_string(obj["symbol"], json_pointer(path, "symbol"), code="IR_INVALID")
    if symbol != "self":
        fail("IR_REFERENCE_UNKNOWN", "v1 只允许 POSITION.symbol=self", json_pointer(path, "symbol"))
    return {"kind": "POSITION", "field": field_name, "symbol": "self"}


def _use_timeframe(value: object, path: str, ctx: _RuleContext) -> None:
    tf = expect_string(value, path, code="IR_TIMEFRAME_UNSUPPORTED")
    if tf not in SUPPORTED_TIMEFRAMES:
        fail("IR_TIMEFRAME_UNSUPPORTED", f"周期 {tf!r} 不受支持", path, timeframe=tf)
    if tf not in ctx.timeframes:
        fail(
            "IR_REFERENCE_UNKNOWN",
            f"周期 {tf!r} 未在规则 timeframes 中声明",
            path,
            timeframe=tf,
        )
    ctx.used_timeframes.add(tf)


def _offset(value: object, path: str) -> int:
    if value is None:
        return 0
    return expect_int(value, path, code="IR_INVALID", minimum=0)


def _check_indicator_params(name: str, value: object, path: str) -> dict[str, Any]:
    spec = _INDICATOR_PARAMS[name]
    if not isinstance(value, dict):
        fail("IR_INVALID", "指标 params 必须是对象", path)
    obj = dict(value)
    extra = sorted(set(obj) - spec["allowed"])
    if extra:
        fail("IR_REFERENCE_UNKNOWN", f"指标 {name} 不支持参数 {extra[0]}", json_pointer(path, extra[0]))
    for required in spec["required"]:
        if required not in obj:
            fail("IR_REFERENCE_UNKNOWN", f"指标 {name} 缺少参数 {required}", json_pointer(path, required))
    for key, item in obj.items():
        if key == "band":
            text = expect_string(item, json_pointer(path, key), code="IR_INVALID")
            if text not in _BOLL_BANDS:
                fail("IR_INVALID", "boll.band 只允许 upper/middle/lower", json_pointer(path, key))
            obj[key] = text
        elif key == "std":
            std = as_decimal(item)
            if std is None or std <= 0:
                fail("IR_PARAM_INVALID", "boll.std 必须大于 0", json_pointer(path, key))
        else:
            obj[key] = expect_int(item, json_pointer(path, key), code="IR_PARAM_INVALID", minimum=1)
    if name == "macd":
        fast = int(obj["fast"])
        slow = int(obj["slow"])
        if fast >= slow:
            fail("IR_PARAM_INVALID", "macd.fast 必须小于 slow", path)
        if "signal" in obj and int(obj["signal"]) < 1:
            fail("IR_PARAM_INVALID", "macd.signal 必须 ≥ 1", json_pointer(path, "signal"))
    elif "period" in obj and int(obj["period"]) < 2:
        fail("IR_PARAM_INVALID", f"{name}.period 必须 ≥ 2", json_pointer(path, "period"))
    return obj


# ------------------------------------------------------------------ 状态机
def _check_state_machine(value: object, path: str, ctx: _RuleContext) -> dict[str, Any]:
    obj = expect_object(value, path, code="IR_INVALID", allowed=frozenset({"initial", "states"}))
    require_keys(obj, ("initial", "states"), path, code="IR_INVALID")
    initial = expect_string(obj["initial"], json_pointer(path, "initial"), code="IR_INVALID")
    states_raw = expect_object(obj["states"], json_pointer(path, "states"), code="IR_INVALID")
    if not states_raw:
        fail("IR_INVALID", "state_machine.states 不能为空", json_pointer(path, "states"))
    # 运行态空仓唯一为 FLAT：initial 固定 FLAT，且不得再用 IDLE 表示空仓。
    if initial != FLAT_STATE:
        fail(
            "IR_INVALID",
            f"状态机 initial 必须为 {FLAT_STATE}（运行态空仓唯一表示）",
            json_pointer(path, "initial"),
        )
    if FLAT_STATE not in states_raw:
        fail(
            "IR_REFERENCE_UNKNOWN",
            f"状态机必须声明 {FLAT_STATE} 状态",
            json_pointer(path, "states"),
        )
    for forbidden in FORBIDDEN_STATE_NAMES:
        if forbidden in states_raw:
            fail(
                "IR_INVALID",
                f"{forbidden} 不进入状态机；空仓唯一状态为 {FLAT_STATE}",
                json_pointer(json_pointer(path, "states"), forbidden),
            )
    states: dict[str, Any] = {}
    exit_to_flat = False
    for state_name, raw_state in states_raw.items():
        state_path = json_pointer(json_pointer(path, "states"), state_name)
        if not str(state_name).strip():
            fail("IR_INVALID", "状态名不能为空", state_path)
        state_obj = expect_object(raw_state, state_path, code="IR_INVALID", allowed=frozenset({"on"}))
        require_keys(state_obj, ("on",), state_path, code="IR_INVALID")
        raw_transitions = expect_array(state_obj["on"], json_pointer(state_path, "on"), code="IR_INVALID")
        transitions: list[dict[str, Any]] = []
        for index, raw_transition in enumerate(raw_transitions):
            transition = _check_transition(
                raw_transition,
                json_pointer(json_pointer(state_path, "on"), index),
                ctx,
                states_raw,
            )
            if str(state_name) != FLAT_STATE and transition["to"] == FLAT_STATE:
                exit_to_flat = True
            transitions.append(transition)
        states[str(state_name)] = {"on": transitions}
    if not exit_to_flat:
        fail(
            "IR_INVALID",
            f"状态机必须声明退出到 {FLAT_STATE} 的转移（exit={FLAT_STATE}）",
            json_pointer(path, "states"),
        )
    return {"initial": initial, "states": states}


def _check_transition(
    value: object,
    path: str,
    ctx: _RuleContext,
    states: dict[str, Any],
) -> dict[str, Any]:
    obj = expect_object(value, path, code="IR_INVALID", allowed=frozenset({"to", "when", "actions"}))
    require_keys(obj, ("to", "when"), path, code="IR_INVALID")
    target = expect_string(obj["to"], json_pointer(path, "to"), code="IR_INVALID")
    if target not in states:
        fail("IR_REFERENCE_UNKNOWN", f"转移目标 {target!r} 未声明", json_pointer(path, "to"))
    when = _check_condition(obj["when"], json_pointer(path, "when"), ctx, depth=1)
    transition: dict[str, Any] = {"to": target, "when": when}
    if "actions" in obj:
        transition["actions"] = _check_actions(obj["actions"], json_pointer(path, "actions"), ctx)
    return transition


# ------------------------------------------------------------------ 动作
def _check_actions(value: object, path: str, ctx: _RuleContext) -> list[dict[str, Any]]:
    actions = expect_array(value, path, code="IR_INVALID")
    normalized: list[dict[str, Any]] = []
    trade_types: list[str] = []
    for index, action in enumerate(actions):
        action_path = json_pointer(path, index)
        action_obj = _check_action(action, action_path, ctx)
        action_type = str(action_obj["type"])
        if action_type in TRADE_ACTION_TYPES:
            trade_types.append(action_type)
        normalized.append(action_obj)
    if len(trade_types) > 1:
        fail("IR_INVALID", "同一次评估最多允许一个交易动作（OPEN/CLOSE/CANCEL）", path)
    if "OPEN" in trade_types and "CLOSE" in trade_types:
        fail("IR_INVALID", "同一次评估不能同时 OPEN 与 CLOSE", path)
    return normalized


def _check_action(value: object, path: str, ctx: _RuleContext) -> dict[str, Any]:
    obj = expect_object(value, path, code="IR_INVALID")
    action_type = expect_string(obj.get("type"), json_pointer(path, "type"), code="IR_INVALID")
    if action_type not in ACTION_TYPES:
        fail("IR_INVALID", f"不支持的动作类型 {action_type!r}", json_pointer(path, "type"))
    ctx.has_action = True
    if action_type == "OPEN":
        obj = expect_object(
            value,
            path,
            code="IR_INVALID",
            allowed=frozenset({"type", "direction", "lots", "stop", "take_profit"}),
        )
        require_keys(obj, ("type", "direction", "lots"), path, code="IR_INVALID")
        direction = expect_string(obj["direction"], json_pointer(path, "direction"), code="IR_INVALID")
        if direction not in ("LONG", "SHORT"):
            fail("IR_INVALID", "OPEN.direction 只允许 LONG/SHORT", json_pointer(path, "direction"))
        lots = obj["lots"]
        if not (lots == "risk" or is_int(lots)):
            fail("IR_INVALID", "OPEN.lots 只允许正整数或 risk", json_pointer(path, "lots"))
        if is_int(lots) and int(lots) < 1:
            fail("IR_INVALID", "OPEN.lots 必须 ≥ 1", json_pointer(path, "lots"))
        normalized: dict[str, Any] = {"type": "OPEN", "direction": direction, "lots": lots}
        if "stop" in obj:
            normalized["stop"] = _check_stop(obj["stop"], json_pointer(path, "stop"), ctx)
        if "take_profit" in obj:
            normalized["take_profit"] = _check_take_profit(
                obj["take_profit"],
                json_pointer(path, "take_profit"),
                ctx,
                has_stop="stop" in obj,
            )
        return normalized
    if action_type == "CLOSE":
        obj = expect_object(
            value,
            path,
            code="IR_INVALID",
            allowed=frozenset({"type", "scope", "lots"}),
        )
        require_keys(obj, ("type", "scope"), path, code="IR_INVALID")
        scope = expect_string(obj["scope"], json_pointer(path, "scope"), code="IR_INVALID")
        if scope != "rule":
            fail("IR_REFERENCE_UNKNOWN", "v1 只允许 scope=rule", json_pointer(path, "scope"))
        normalized = {"type": "CLOSE", "scope": "rule"}
        if "lots" in obj:
            lots = obj["lots"]
            if not is_int(lots) or int(lots) < 1:
                fail("IR_INVALID", "CLOSE.lots 必须为正整数（省略=全平）", json_pointer(path, "lots"))
            normalized["lots"] = int(lots)
        return normalized
    if action_type == "CANCEL":
        obj = expect_object(value, path, code="IR_INVALID", allowed=frozenset({"type", "scope"}))
        require_keys(obj, ("type", "scope"), path, code="IR_INVALID")
        scope = expect_string(obj["scope"], json_pointer(path, "scope"), code="IR_INVALID")
        if scope != "rule":
            fail("IR_REFERENCE_UNKNOWN", "v1 只允许 scope=rule", json_pointer(path, "scope"))
        return {"type": action_type, "scope": "rule"}
    if action_type in ("SET_PHASE", "SET_REASON"):
        obj = expect_object(value, path, code="IR_INVALID", allowed=frozenset({"type", "value"}))
        require_keys(obj, ("type", "value"), path, code="IR_INVALID")
        text = expect_string(obj["value"], json_pointer(path, "value"), code="IR_INVALID", max_length=200)
        return {"type": action_type, "value": text}
    # NOOP
    expect_object(value, path, code="IR_INVALID", allowed=frozenset({"type"}))
    return {"type": "NOOP"}


def _check_take_profit(
    value: object,
    path: str,
    ctx: _RuleContext,
    *,
    has_stop: bool,
) -> dict[str, Any]:
    """校验止盈结构：与 stop 同结构，RR 按止损距离 × ratio 推导。

    旧版裸绝对价格（``take_profit: 3600``）已明确拒绝，统一 ``IR_INVALID``，
    避免「距离」与「绝对价」两种语义在同一字段里混用。
    """
    if not isinstance(value, dict):
        fail(
            "IR_INVALID",
            "take_profit 必须与 stop 同结构（kind + mult/value）；不再接受绝对价格",
            path,
        )
    obj = expect_object(
        value,
        path,
        code="IR_INVALID",
        allowed=frozenset({"kind", "mult", "value", "period", "tf"}),
    )
    kind = expect_string(obj.get("kind"), json_pointer(path, "kind"), code="IR_INVALID")
    if kind not in TAKE_PROFIT_KINDS:
        fail("IR_INVALID", f"不支持的止盈类型 {kind!r}", json_pointer(path, "kind"))
    if kind != "RR":
        return _check_stop(obj, path, ctx)
    if not has_stop:
        fail(
            "IR_INVALID",
            "RR 止盈必须同时声明 stop（按止损距离 × ratio 计算）",
            path,
        )
    if "value" in obj:
        fail(
            "IR_INVALID",
            "RR 止盈只接受 mult（止损距离倍数），不接受 value",
            json_pointer(path, "value"),
        )
    if "period" in obj:
        fail("IR_INVALID", "RR 止盈不支持 period（跟随 stop 的周期）", json_pointer(path, "period"))
    if "tf" in obj:
        fail("IR_INVALID", "RR 止盈不支持 tf（跟随 stop 的周期）", json_pointer(path, "tf"))
    if "mult" not in obj:
        fail("IR_INVALID", "RR 止盈必须提供 mult", json_pointer(path, "mult"))
    mult = as_decimal(obj["mult"])
    if mult is None or mult <= 0:
        fail("IR_INVALID", "RR.mult 必须大于 0", json_pointer(path, "mult"))
    return {"kind": "RR", "mult": obj["mult"]}


def _check_stop(value: object, path: str, ctx: _RuleContext) -> dict[str, Any]:
    obj = expect_object(
        value,
        path,
        code="IR_INVALID",
        allowed=frozenset({"kind", "mult", "value", "period", "tf"}),
    )
    require_keys(obj, ("kind",), path, code="IR_INVALID")
    kind = expect_string(obj["kind"], json_pointer(path, "kind"), code="IR_INVALID")
    if kind not in STOP_KINDS:
        fail("IR_INVALID", f"不支持的止损类型 {kind!r}", json_pointer(path, "kind"))
    normalized: dict[str, Any] = {"kind": kind}
    if kind == "ATR":
        if "mult" not in obj:
            fail("IR_INVALID", "ATR 止损必须提供 mult", json_pointer(path, "mult"))
        mult = as_decimal(obj["mult"])
        if mult is None or mult <= 0:
            fail("IR_INVALID", "ATR.mult 必须大于 0", json_pointer(path, "mult"))
        normalized["mult"] = obj["mult"]
        if "period" in obj:
            # 预设的 ``atr`` 参数必须落到 ATR 周期；缺失时由运行时默认周期兜底，
            # 但显式值不得被吞掉或降级为默认值。
            normalized["period"] = expect_int(obj["period"], json_pointer(path, "period"), code="IR_INVALID", minimum=2)
    else:
        if "period" in obj:
            fail(
                "IR_INVALID",
                f"{kind} 止损不支持 period（仅 ATR 使用）",
                json_pointer(path, "period"),
            )
        if "value" not in obj:
            fail("IR_INVALID", f"{kind} 止损必须提供 value", json_pointer(path, "value"))
        stop_value = as_decimal(obj["value"])
        if stop_value is None or stop_value <= 0:
            fail("IR_INVALID", f"{kind}.value 必须大于 0", json_pointer(path, "value"))
        normalized["value"] = obj["value"]
    if "tf" in obj:
        _use_timeframe(obj["tf"], json_pointer(path, "tf"), ctx)
        normalized["tf"] = str(obj["tf"])
    return normalized


# ------------------------------------------------------------------ 执行/冷却
def _check_execution(value: object, path: str) -> dict[str, Any]:
    obj = expect_object(value, path, code="IR_INVALID", allowed=IR_EXECUTION_KEYS)
    require_keys(obj, ("mode",), path, code="IR_INVALID")
    for key in obj:
        if any(hint in key.lower() for hint in _TTL_HINTS):
            fail("IR_INVALID", "v1 不设 TTL/等待根数：intent 只活到下一根执行 bar 开盘", json_pointer(path, key))
    mode = expect_string(obj["mode"], json_pointer(path, "mode"), code="IR_INVALID")
    if mode not in EXECUTION_MODES:
        fail("IR_INVALID", "execution.mode 只允许 next_open", json_pointer(path, "mode"))
    normalized: dict[str, Any] = {"mode": "next_open"}
    if "max_slippage_ticks" in obj:
        normalized["max_slippage_ticks"] = expect_int(
            obj["max_slippage_ticks"], json_pointer(path, "max_slippage_ticks"), code="IR_INVALID", minimum=0
        )
    return normalized


def _check_cooldown(value: object, path: str) -> dict[str, Any]:
    if value is None:
        return {"after_open_bars": 0, "after_close_bars": 0, "scope": "entry"}
    obj = expect_object(value, path, code="IR_INVALID", allowed=IR_COOLDOWN_KEYS)
    after_open = expect_int(
        obj.get("after_open_bars", 0), json_pointer(path, "after_open_bars"), code="IR_INVALID", minimum=0
    )
    after_close = expect_int(
        obj.get("after_close_bars", 0), json_pointer(path, "after_close_bars"), code="IR_INVALID", minimum=0
    )
    scope = expect_string(obj.get("scope", "entry"), json_pointer(path, "scope"), code="IR_INVALID")
    if scope not in ("entry", "exit", "all"):
        fail("IR_INVALID", "cooldown.scope 只允许 entry/exit/all", json_pointer(path, "scope"))
    return {"after_open_bars": after_open, "after_close_bars": after_close, "scope": scope}


# ------------------------------------------------------------------ PLAN 一致性
def _check_plan_consistency(ir: dict[str, Any], plan: dict[str, Any]) -> None:
    """PLAN 与 IR 必须一一对应；任一不一致统一 ``PLAN_RULE_MISMATCH``。

    INV-PLAN-05：rule id 集合、universe、timeframes、execution 任一不一致都
    属于 PLAN 与执行路径不匹配，不得拆成多个 IR_* 码让调用方误以为只是 IR 本体问题。
    """
    plan_ids = {str(rule["id"]) for rule in plan.get("rules", [])}
    ir_ids = {str(rule["id"]) for rule in ir["rules"]}
    if plan_ids != ir_ids:
        fail(
            "PLAN_RULE_MISMATCH",
            "IR 规则与 PLAN 规则不一致",
            "/rules",
            missing=sorted(plan_ids - ir_ids),
            extra=sorted(ir_ids - plan_ids),
        )
    plan_universe = plan["universe"]
    ir_universe = ir["universe"]
    if is_auto_universe(plan_universe) or is_auto_universe(ir_universe):
        # auto policy：必须与 PLAN 规范化后的对象完全相等（不只是 symbols 集合）。
        if plan_universe != ir_universe:
            fail(
                "PLAN_RULE_MISMATCH",
                "IR universe 必须与 PLAN 规范化后的 auto policy 完全一致",
                "/universe",
                plan=plan_universe,
                ir=ir_universe,
            )
    else:
        plan_symbols = {str(symbol).lower() for symbol in plan_universe["symbols"]}
        ir_symbols = {str(symbol).lower() for symbol in ir_universe["symbols"]}
        if plan_symbols != ir_symbols:
            fail(
                "PLAN_RULE_MISMATCH",
                "IR universe 必须与 PLAN 完全一致",
                "/universe",
                plan=sorted(plan_symbols),
                ir=sorted(ir_symbols),
            )
    plan_timeframes = set(plan["timeframes"]["evaluation"])
    ir_timeframes = set(ir["timeframes"]["evaluation"])
    if plan_timeframes != ir_timeframes:
        fail(
            "PLAN_RULE_MISMATCH",
            "IR timeframes.evaluation 必须与 PLAN 完全一致",
            "/timeframes/evaluation",
            plan=sorted(plan_timeframes, key=timeframe_minutes),
            ir=sorted(ir_timeframes, key=timeframe_minutes),
        )
    if plan["timeframes"]["execution"] != ir["timeframes"]["execution"]:
        fail(
            "PLAN_RULE_MISMATCH",
            "IR execution 必须与 PLAN 完全一致",
            "/timeframes/execution",
            plan=plan["timeframes"]["execution"],
            ir=ir["timeframes"]["execution"],
        )


def _required_data(ir: dict[str, Any]) -> list[dict[str, str]]:
    return required_data(ir)


__all__ = [
    "IR_COOLDOWN_KEYS",
    "IR_RULE_KEYS",
    "IR_TOP_KEYS",
    "IrValidation",
    "StrategyContractViolation",
    "validate_ir",
]
